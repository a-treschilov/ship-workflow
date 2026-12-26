"""Validate observations declared for a bounded recovery."""

import importlib.util
from pathlib import Path
from datetime import datetime, timedelta, timezone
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

    def test_unstarted_scheduler_bound_task_remains_launchable_after_ten_seconds(self):
        now = datetime.now(timezone.utc)
        deadline = now + timedelta(hours=1)
        state_hash = "a" * 64
        phase = "auto-gates-" + state_hash
        value = {"repos": ["api"], "repo_paths": {"api": "/repo"},
                 "required_gates": {"api": [{"id": "check", "kind": "empirical",
                     "recovery_probe": {"argv": ["/bin/check"], "unavailable_exit_code": 7}}]}}
        files = {}
        workflow = SimpleNamespace(contract=Mock(return_value=value), guarded_sha=Mock(return_value=state_hash),
            guarded_exists=Mock(side_effect=lambda path, _: str(path) in files),
            repo_handoffs=SimpleNamespace(consumer_locks=Mock(return_value=[{"path": "/lock", "mode": "exclusive"}])),
            check_paths=SimpleNamespace(artifact=Mock(return_value=Path("/run/failure.json"))))
        journal = SimpleNamespace(autonomous_deadline=Mock(return_value=deadline),
            publish=Mock(side_effect=lambda path, data, **_: files.update({str(path): data})),
            read=Mock(side_effect=lambda path: (files[str(path)], "hash")),
            inspect_current=Mock(return_value={"status": "absent"}), parse_deadline=Mock(side_effect=datetime.fromisoformat),
            start_worker=Mock(side_effect=[RuntimeError("controller stopped"), None]))
        gates = SimpleNamespace(workflow=workflow, journal=journal, runtime=SimpleNamespace(guard=Mock()))

        class Earlier(datetime):
            @classmethod
            def now(cls, tz=None):
                return now - timedelta(seconds=20)

        args = ("/run/contract.json", "api", "/run/api/state.json", phase, "check", "before")
        with patch.object(probe, "gates_module", return_value=gates), patch.object(probe, "ensure_history_lock"):
            with patch.object(probe, "datetime", Earlier), self.assertRaisesRegex(RuntimeError, "controller stopped"):
                probe.observe(*args)
            result = probe.observe(*args)
        self.assertEqual("running", result["status"])
        self.assertEqual(deadline.isoformat(), journal.start_worker.call_args.kwargs["deadline"])
        self.assertEqual(1, journal.publish.call_count)

    def test_expired_recorded_task_is_not_rewritten_or_launched(self):
        now = datetime.now(timezone.utc)
        state_hash = "b" * 64
        phase = "auto-gates-" + state_hash
        value = {"repos": ["api"], "repo_paths": {"api": "/repo"},
                 "required_gates": {"api": [{"id": "check", "kind": "empirical",
                     "recovery_probe": {"argv": ["/bin/check"], "unavailable_exit_code": 7}}]}}
        files = {}
        workflow = SimpleNamespace(contract=Mock(return_value=value), guarded_sha=Mock(return_value=state_hash),
            guarded_exists=Mock(side_effect=lambda path, _: str(path) in files),
            repo_handoffs=SimpleNamespace(consumer_locks=Mock(return_value=[{"path": "/lock", "mode": "exclusive"}])),
            check_paths=SimpleNamespace(artifact=Mock(return_value=Path("/run/failure.json"))))
        journal = SimpleNamespace(autonomous_deadline=Mock(side_effect=[None, now + timedelta(hours=1)]),
            publish=Mock(side_effect=lambda path, data, **_: files.update({str(path): data})),
            read=Mock(side_effect=lambda path: (files[str(path)], "hash")),
            inspect_current=Mock(return_value={"status": "absent"}), parse_deadline=Mock(side_effect=datetime.fromisoformat),
            start_worker=Mock(side_effect=RuntimeError("controller stopped")))
        gates = SimpleNamespace(workflow=workflow, journal=journal, runtime=SimpleNamespace(guard=Mock()))

        class Earlier(datetime):
            @classmethod
            def now(cls, tz=None):
                return now - timedelta(seconds=20)

        args = ("/run/contract.json", "api", "/run/api/state.json", phase, "check", "before")
        with patch.object(probe, "gates_module", return_value=gates), patch.object(probe, "ensure_history_lock"):
            with patch.object(probe, "datetime", Earlier), self.assertRaisesRegex(RuntimeError, "controller stopped"):
                probe.observe(*args)
            saved = dict(next(iter(files.values())))
            result = probe.observe(*args)
        self.assertEqual("blocked", result["status"])
        self.assertIn("expired before launch", result["reason"])
        self.assertEqual(saved, next(iter(files.values())))
        self.assertEqual(1, journal.publish.call_count)
        self.assertEqual(1, journal.start_worker.call_count)


if __name__ == "__main__":
    unittest.main()
