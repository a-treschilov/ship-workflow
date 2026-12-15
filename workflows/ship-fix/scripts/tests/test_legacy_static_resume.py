"""Preserve already-created autonomous static check tasks across upgrades."""

import unittest
from unittest.mock import patch
import sys
import json
from pathlib import Path

import test_autonomous_slice_implementation as implementation
import test_autonomous_gates as gate_tests


class LegacyStaticResumeTests(implementation.AutonomousSliceImplementationTests):
    def test_unstarted_legacy_slice_check_is_not_rewritten_or_reexecuted(self):
        self.c["pre_review_checks"]["api"][0]["kind"] = "static"
        args, _ = self.prepare_run(check_code="print('historical command')")
        self.assertEqual("implemented", self.run_step(implementation.auto, args)["status"])
        checks = implementation.slice_checks
        original = checks.parameters

        def historical(*args, **kwargs):
            identifier, output, scope, argv = original(*args, **kwargs)
            return identifier, output, scope, [item for item in argv if item != "--empirical-only"]

        with patch.object(checks, "parameters", side_effect=historical), \
             patch.object(checks.journal, "start_worker", return_value=None):
            started = checks.advance(self.project, self.contract, "api", "a")
        self.assertEqual("running", started["status"])
        task = self.run / "operations" / (started["phase_id"] + "-gate-task.json")
        before = task.read_bytes()
        with patch.object(checks.journal, "start_worker") as start:
            result = checks.advance(self.project, self.contract, "api", "a")
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual(before, task.read_bytes())
        start.assert_not_called()


class LegacyRepoStaticResumeTests(gate_tests.AutonomousGateTests):
    def exercise_historical_task(self, kind):
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        group = {"preflight": "preflight_checks", "pre-review": "pre_review_checks", "gates": "required_gates"}[kind]
        self.c[group]["api"][0]["kind"] = "static"
        self.c[group]["api"][0].pop("command", None)
        self.c[group]["api"][0]["argv"] = [sys.executable, "-c", "print('historical')"]
        if kind == "preflight":
            self.save("contract.json", self.c)
            self.move("initialized")
        elif kind == "pre-review":
            self.implemented()
        else:
            self.c[group]["api"][0]["command"] = "historical"
            self.c[group]["api"][0].pop("argv")
            self.reviewed("print('historical')")
        gates = gate_tests.gates
        original = gates.parameters
        flag = "--independent-static" if kind == "gates" else "--empirical-only"

        def historical(*args, **kwargs):
            identifier, group, statuses, output, argv = original(*args, **kwargs)
            return identifier, group, statuses, output, [item for item in argv if item != flag]

        with patch.object(gates, "parameters", side_effect=historical), \
             patch.object(gates.journal, "start_worker", return_value=None):
            started = gates.advance(self.project, self.contract, "api", kind=kind)
        self.assertEqual("running", started["status"])
        task = self.run / "operations" / (started["phase_id"] + "-gate-task.json")
        before = task.read_bytes()
        with patch.object(gates.journal, "start_worker") as start:
            result = gates.advance(self.project, self.contract, "api", kind=kind)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual(before, task.read_bytes())
        start.assert_not_called()
        old = json.loads(before)
        expected = {**old, "argv": [*old["argv"], flag]}
        # Insert the flag at its canonical location, not at an arbitrary position.
        canonical = original(self.run / "contract.json", gate_tests.workflow.contract(self.contract), "api",
            gate_tests.workflow.history(self.run / "api")[-1][2], old["state_sha256"], kind)[-1]
        expected["argv"] = canonical
        for observed, status in (("running", "running"), ("uncertain", "uncertain"), ("finished", "blocked")):
            with patch.object(gates.journal, "inspect", return_value={"status": observed}):
                result = gates.historical_static_status(self.run / "contract.json", task, expected, flag)
            self.assertEqual(status, result["status"])
        with patch.object(gates.journal, "inspect", return_value={"status": "uncertain", "process": {"status": "exited"}}):
            result = gates.historical_static_status(self.run / "contract.json", task, expected, flag)
        self.assertEqual("blocked", result["status"])
        self.assertIsNone(gates.historical_static_status(self.run / "contract.json", task,
                          {**expected, "cwd": "/different"}, flag))
        retirement = gates.gate_preintent_retry if kind == "gates" else gates.preintent_retry
        marker, *_ = retirement.paths(Path(self.contract), started["phase_id"])
        marker.write_text("{}")
        with patch.object(gates.journal, "start_worker") as start:
            result = gates.advance(self.project, self.contract, "api", kind=kind)
        self.assertEqual("blocked", result["status"], result)
        start.assert_not_called()

    def test_unstarted_legacy_preflight_is_not_rewritten_or_reexecuted(self):
        self.exercise_historical_task("preflight")

    def test_unstarted_legacy_pre_review_is_not_rewritten_or_reexecuted(self):
        self.exercise_historical_task("pre-review")

    def test_unstarted_legacy_gates_are_not_rewritten_or_reexecuted(self):
        self.exercise_historical_task("gates")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([
        LegacyStaticResumeTests("test_unstarted_legacy_slice_check_is_not_rewritten_or_reexecuted"),
        *(LegacyRepoStaticResumeTests(name) for name in (
            "test_unstarted_legacy_preflight_is_not_rewritten_or_reexecuted",
            "test_unstarted_legacy_pre_review_is_not_rewritten_or_reexecuted",
            "test_unstarted_legacy_gates_are_not_rewritten_or_reexecuted"))])
