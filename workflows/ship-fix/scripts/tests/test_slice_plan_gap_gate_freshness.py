"""A gate repair checks the whole recorded integration source, including siblings."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from contextlib import contextmanager


PATH = Path(__file__).resolve().parents[2] / "lib" / "slice_author_binding.py"
SPEC = importlib.util.spec_from_file_location("plan_gap_gate_freshness", PATH)
binding = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(binding)


class ReachedFreshness(Exception):
    pass


class GateRepairFreshnessTests(unittest.TestCase):
    def test_gate_integration_audit_uses_historical_boundary(self):
        calls = []
        @contextmanager
        def boundary(cache):
            calls.append("enter")
            yield
            calls.append("exit")
        workflow = SimpleNamespace(guarded_load=lambda path, value: {"status": "gates-passed"},
                                   historical_gate_boundary=boundary)
        observation = {"gate_failure": {"path": "failure"}, "ready_state": {"path": "/run/state.json"}}
        with patch.object(binding, "_verify_historical", return_value=["sealed"]) as verify:
            self.assertEqual(["sealed"], binding.verify_historical("/run/contract.json", {}, "repo", "a", observation,
                                                               "2026-01-01T00:00:00Z", workflow=workflow))
            verify.assert_called_once()
        self.assertEqual(["enter", "exit"], calls)

    def test_integration_gate_repair_checks_all_recorded_slice_sources(self):
        state_path = Path("/run/repo/slices/a/state-5.json")
        reservation = {"slice_id": "a", "slice_state_path": str(state_path), "path": "/run/failure.json", "sha256": "sha"}
        slice_event = {"status": "edited-unverified", "touched": ["a.txt"], "source_manifest": "/run/source.json"}
        def history(directory, value):
            if str(directory).endswith("/slices/a"):
                return [(5, state_path, slice_event)]
            return [(6, Path("/run/repo/state-6.json"), {"status": "gates-passed", "slice_gate_reservation": reservation})]
        observed = []
        def fresh(value, repo, source, scope, excludes):
            observed.append((source, scope))
            raise ReachedFreshness
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        workflow = SimpleNamespace(checked_slice_schedule=lambda *args: ({"slices": [{"id": "a"}]}, {}),
            history=history, require=require, validate_history=lambda *args: None,
            guarded_sha=lambda *args: "sha", event_manifest=lambda *args: {"files": {"a.txt": "a", "b.txt": "b"}},
            capture_policy=lambda *args: ([], []), fresh=fresh)
        failure = SimpleNamespace(verify_historical=lambda *args, **kwargs: {"failures": []})
        value = {"slice_schedules": {"repo": {"path": "/run/schedule.json"}}}
        with patch.object(binding, "gate_components", return_value=(failure, object())):
            with self.assertRaises(ReachedFreshness):
                binding.observe("/run/contract.json", value, "repo", "a", workflow=workflow,
                                repair_state=str(state_path), gate_failure={"path": "/run/failure.json", "sha256": "sha"})
        self.assertEqual([("/run/source.json", ["a.txt", "b.txt"])], observed)


if __name__ == "__main__":
    unittest.main()
