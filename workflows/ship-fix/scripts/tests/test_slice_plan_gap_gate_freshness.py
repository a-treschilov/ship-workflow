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

    def test_failed_check_gate_audit_uses_historical_boundary(self):
        calls = []
        @contextmanager
        def boundary(cache):
            calls.append("enter")
            yield
            calls.append("exit")
        ready = {"status": "implemented", "slice_failed_check_reservation": {"path": "/run/auth"}}
        workflow = SimpleNamespace(guarded_load=lambda path, value: ready, historical_gate_boundary=boundary)
        observation = {"gate_failure": {"path": "failure"}, "ready_state": {"path": "/run/state.json"}}
        with patch.object(binding, "_verify_historical", return_value=["sealed"]):
            self.assertEqual(["sealed"], binding.verify_historical("/run/contract.json", {}, "repo", "a", observation,
                                                               "2026-01-01T00:00:00Z", workflow=workflow))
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

    def test_failed_check_gate_source_allows_only_checkpoint_sibling_changes(self):
        state_path = Path("/run/repo/slices/b/state-4.json")
        ready_path = Path("/run/repo/state-6.json")
        gate_failure = {"path": "/run/failure.json", "sha256": "sha"}
        repair = {"path": str(state_path), "sha256": "sha"}
        gate = {"slice_id": "b", "slice_state_path": str(state_path), "slice_state_sha256": "sha", **gate_failure}
        ready = {"status": "implemented", "at": "1", "slice_failed_check_reservation": {"path": "/run/auth"},
                 "slice_gate_reservation": gate, "scope": [], "source_scope": []}
        original = {"repo_path": "/repo", "head": None, "files": {"a.txt": "a1", "b.txt": "b1"}, "fingerprint": "digest"}
        checkpoint_source = {**original, "files": {"a.txt": "a2", "b.txt": "b1"}}
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        names = SimpleNamespace(files=dict, keys=lambda values: set(values))
        def run(status, sibling, own):
            target = {"status": status, "at": "1", "touched": ["b.txt"], "integration_path": "/run/checkpoint"}
            source = {**original, "files": {"a.txt": sibling, "b.txt": own}}
            observation = {"schema_version": 1, "repo": "repo", "slice_id": "b", "contract_sha256": "sha",
                "schedule_sha256": "schedule", "ready_state": {"path": str(ready_path), "sha256": "sha"},
                "accepted_slices": {}, "scope_coverage": ["b.txt"], "manifest": source, "ambient_manifest": None,
                "repair_state": repair, "gate_failure": gate_failure}
            records = {str(ready_path): ready, "/run/failure.json":
                ({"dependency_checkpoint": {"path": "/run/checkpoint", "sha256": "sha"}}
                 if status == "accepted" else {}), "/run/checkpoint": {"start_manifest": "/run/start"}}
            workflow = SimpleNamespace(require=require, guarded_sha=lambda *_: "sha", timestamp=lambda _: 1,
                checked_slice_schedule=lambda *_: ({"slices": [{"id": "b", "write_scope": ["b.txt"]}]},
                                                    {"schedule_sha256": "schedule"}),
                history=lambda path, _: ([(4, state_path, target)] if str(path).endswith("/slices/b") else [(6, ready_path, ready)]),
                history_snapshot=lambda *_: [(6, ready_path, ready, "sha")], validate_history_historical=lambda *_: None,
                event_manifest=lambda value, repo, event: original, guarded_load=lambda path, value: records[str(path)],
                source_names=lambda *_: names, manifest=lambda *_: checkpoint_source,
                state=SimpleNamespace(digest=lambda _: "digest", MISSING=object()))
            failure = SimpleNamespace(verify_historical=lambda *args, **kwargs: (_ for _ in ()).throw(ReachedFreshness()))
            with patch.object(binding, "initial_projection", return_value=(original, [])), \
                 patch.object(binding, "gate_components", return_value=(failure, object())):
                return binding._verify_historical("/run/contract.json", {"slice_schedules": {"repo": {}}}, "repo", "b",
                                                  observation, "1", workflow=workflow)
        for status in ("accepted", "edited-unverified"):
            with self.subTest(status=status):
                with self.assertRaises(ReachedFreshness):
                    run(status, "a2", "b1")
                for sibling, own in (("unexpected", "b1"), ("a2", "changed")):
                    with self.assertRaisesRegex(ValueError, "Slice repair source differs from review"):
                        run(status, sibling, own)


if __name__ == "__main__":
    unittest.main()
