"""Validate observations declared for a bounded recovery."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[2] / "lib" / "recovery_probe.py"
spec = importlib.util.spec_from_file_location("recovery_probe_subject", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class RecoveryProbeTests(unittest.TestCase):
    def test_exact_argv_and_nonzero_unavailable_exit_are_required(self):
        valid = {"argv": ["/bin/check", "--health"], "unavailable_exit_code": 7}
        self.assertEqual(valid, probe.validate(valid))
        for invalid in ({}, {**valid, "argv": []}, {**valid, "argv": ["bad\0arg"]},
                        {**valid, "unavailable_exit_code": 0}, {**valid, "unavailable_exit_code": True},
                        {**valid, "unavailable_exit_code": 256}, {**valid, "extra": 1}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                probe.validate(invalid)

    def test_observation_identity_binds_state_failure_boundary_and_correction(self):
        state = "a" * 64
        before = probe.identifier(state, "auto-check", "check", "before", "")
        self.assertEqual(before, probe.identifier(state, "auto-check", "check", "before", ""))
        after = probe.identifier(state, "auto-check", "check", "after", "Service restored")
        self.assertNotEqual(before, after)
        self.assertNotEqual(after, probe.identifier(state, "auto-check", "check", "after", "Credentials replaced"))
        for boundary, reason in (("before", "unexpected"), ("after", ""), ("other", "reason")):
            with self.subTest(boundary=boundary, reason=reason), self.assertRaises(ValueError):
                probe.identifier(state, "auto-check", "check", boundary, reason)

    def test_locked_worker_rejects_an_unbound_task(self):
        journal = SimpleNamespace(read=Mock(return_value=({}, "hash")))
        gates = SimpleNamespace(workflow=Mock(), journal=journal, runtime=SimpleNamespace(guard=Mock()))
        loader = SimpleNamespace(loader=SimpleNamespace(exec_module=Mock()))
        with patch.object(probe.importlib.util, "spec_from_file_location", return_value=loader), \
             patch.object(probe.importlib.util, "module_from_spec", return_value=gates):
            with self.assertRaisesRegex(ValueError, "differs from the locked operation"):
                probe.preflight("/run/contract.json", "recovery-probe-x", ["health"], "/repo", None, [], None)


if __name__ == "__main__":
    unittest.main()
