"""An actual gate failure after launch recovery still reaches its author."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from autonomous_gate_repair_fixtures import AutonomousGateRepairFixture, gate_repair, gate_repair_script, workflow


class GatePreintentRepairTests(AutonomousGateRepairFixture, unittest.TestCase):
    def test_failed_gate_after_launch_retry_is_repaired_and_audited(self):
        self.reviewed()
        self.executable.write_text(gate_repair_script("gate-repair-id"))
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("worker failed before intent")
            return None
        with patch.object(gate_repair.gates.journal, "start_worker", side_effect=fail):
            first = gate_repair.gates.advance(self.project, self.contract, "api")
        self.assertEqual("running", first["status"], first)
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        state = workflow.history(self.run / "api")[-1][2]
        plan = json.loads(Path(state["gate_repair_plan_path"]).read_text())
        self.assertTrue(plan["gate_phase_id"].endswith("-retry-1"), plan)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (first["phase_id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([GatePreintentRepairTests("test_failed_gate_after_launch_retry_is_repaired_and_audited")])
