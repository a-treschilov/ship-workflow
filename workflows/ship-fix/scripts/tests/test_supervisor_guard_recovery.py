"""Guard recovery is bounded by an immutable run-wide history."""

import importlib.util
from pathlib import Path
import unittest

from test_autonomous_schedule import AutonomousScheduleTests, supervisor, workflow


path = Path(__file__).resolve().parents[2] / "lib/supervisor_guard_recovery.py"
spec = importlib.util.spec_from_file_location("ship_test_supervisor_guard_recovery", path)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


class SupervisorGuardRecoveryTests(AutonomousScheduleTests):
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


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SupervisorGuardRecoveryTests) for name in (
        "test_guard_retries_remain_bounded_across_reloads", "test_zero_retry_budget_blocks_first_guard_failure",
        "test_controller_restart_event_is_charged_once"))
