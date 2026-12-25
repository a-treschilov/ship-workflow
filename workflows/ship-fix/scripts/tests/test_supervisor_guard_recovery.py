"""Guard recovery is bounded by an immutable run-wide history."""

import importlib.util
from pathlib import Path
import unittest
from unittest import mock

from autonomous_schedule_fixtures import supervisor, workflow
from lifecycle_fixtures import LifecycleFixture


path = Path(__file__).resolve().parents[2] / "lib/supervisor_guard_recovery.py"
spec = importlib.util.spec_from_file_location("ship_test_supervisor_guard_recovery", path)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class SupervisorGuardRecoveryTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)

    def test_guard_retries_remain_bounded_across_reloads(self):
        contract_hash = workflow.sha(self.contract)
        first = recovery.record(self.contract, contract_hash, -9, workflow=workflow, journal=supervisor.journal,
                                runtime=supervisor.runtime)
        self.assertEqual(("running", 1, 1), (first["status"], first["attempt"], first["limit"]))
        spec = importlib.util.spec_from_file_location("ship_test_supervisor_guard_recovery_reload", path)
        reloaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reloaded)
        second = reloaded.record(self.contract, contract_hash, -9, workflow=workflow, journal=supervisor.journal,
                                 runtime=supervisor.runtime)
        self.assertEqual(("blocked", 2, 1), (second["status"], second["attempt"], second["limit"]))
        Path(first["path"]).write_text("{}")
        with self.assertRaises(ValueError):
            reloaded.record(self.contract, contract_hash, -9, workflow=workflow, journal=supervisor.journal,
                            runtime=supervisor.runtime)

    def test_zero_retry_budget_blocks_first_guard_failure(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        result = recovery.record(self.contract, workflow.sha(self.contract), -9, workflow=workflow,
                                 journal=supervisor.journal, runtime=supervisor.runtime)
        self.assertEqual(("blocked", 1, 0), (result["status"], result["attempt"], result["limit"]))

    def test_controller_restart_event_is_charged_once(self):
        controller = supervisor.load("controller_recovery")
        kwargs = {"workflow": workflow, "journal": supervisor.journal, "runtime": supervisor.runtime, "event_key": "a" * 64}
        first = controller.record(self.contract, workflow.sha(self.contract), RuntimeError("crash"), **kwargs)
        self.assertEqual(first, controller.record(self.contract, workflow.sha(self.contract), RuntimeError("crash"), **kwargs))
        self.assertEqual(1, len(list((self.run / "operations/controller-recovery").glob("*/attempt-*.json"))))
        with self.assertRaises(ValueError):
            controller.record(self.contract, workflow.sha(self.contract), RuntimeError("different"), **kwargs)
        later = {**kwargs, "event_key": "b" * 64}
        self.assertEqual("blocked", controller.record(self.contract, workflow.sha(self.contract), RuntimeError("crash"), **later)["status"])
        self.assertEqual("blocked", controller.record(self.contract, workflow.sha(self.contract), RuntimeError("crash"), **kwargs)["status"])

    def test_inherited_exclusion_blocks_recovery_publication(self):
        policy = ((str(self.run), ("operations/supervisor-guard-recovery",)),)
        with self.assertRaises(ValueError):
            recovery.record(self.contract, workflow.sha(self.contract), -9, workflow=workflow,
                            journal=supervisor.journal, runtime=supervisor.runtime, inherited_policy=policy)
        self.assertFalse((self.run / "operations/supervisor-guard-recovery").exists())

    def test_changed_contract_is_rejected_before_recovery_validation(self):
        digest = workflow.sha(self.contract)
        self.c["autonomy"]["technical_retries"] = 100
        self.save("contract.json", self.c)
        with mock.patch.object(workflow, "contract", side_effect=AssertionError("validation must not run")):
            with self.assertRaisesRegex(ValueError, "Supervisor contract changed"):
                recovery.inspect(self.contract, digest, workflow=workflow, journal=supervisor.journal,
                                 runtime=supervisor.runtime)

    def test_journal_publication_honours_inherited_exclusion(self):
        directory = self.run / "operations" / "private"
        directory.mkdir(parents=True)
        policy = ((str(self.run), ("operations/private",)),)
        with self.assertRaises(ValueError):
            supervisor.journal.publish(directory / "attempt.json", {}, policy_contract=self.contract,
                                       inherited_policy=policy)
        self.assertFalse((directory / "attempt.json").exists())

    def test_controller_recovery_preserves_inherited_exclusion(self):
        controller = supervisor.load("controller_recovery")
        policy = ((str(self.run), ("operations/controller-recovery",)),)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            controller.record(self.contract, workflow.sha(self.contract), RuntimeError("crash"),
                              workflow=workflow, journal=supervisor.journal, runtime=supervisor.runtime,
                              inherited_policy=policy)
        self.assertFalse((self.run / "operations/controller-recovery").exists())


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SupervisorGuardRecoveryTests) for name in (
        "test_guard_retries_remain_bounded_across_reloads", "test_zero_retry_budget_blocks_first_guard_failure",
        "test_controller_restart_event_is_charged_once", "test_inherited_exclusion_blocks_recovery_publication",
        "test_changed_contract_is_rejected_before_recovery_validation", "test_journal_publication_honours_inherited_exclusion",
        "test_controller_recovery_preserves_inherited_exclusion"))
