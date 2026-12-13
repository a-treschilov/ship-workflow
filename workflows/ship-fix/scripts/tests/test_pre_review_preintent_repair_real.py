"""A failed check after pre-intent recovery still reaches its author."""

import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from autonomous_gate_repair_fixtures import AutonomousGateRepairFixture, gate_repair, gate_repair_script, workflow


class PreReviewPreintentRepairTests(AutonomousGateRepairFixture, unittest.TestCase):
    def test_failed_check_after_launch_retry_is_repaired_and_audited(self):
        check = self.c["pre_review_checks"]["api"][0]
        check.pop("command")
        check["argv"] = [sys.executable, "-I", "-B", "-c",
                         "import pathlib; assert pathlib.Path('source.txt').read_text() == 'fixed\\n'"]
        self.save("contract.json", self.c)
        self.ready()
        self.assertEqual("implemented", self.finish_step(gate_repair.implementation)["status"])
        self.executable.write_text(gate_repair_script("pre-review-repair-id"))
        def fail(directory, identifier, argv, cwd, stdin=None, locks=None, *, policy_contract=None, deadline=None):
            launch = {"schema_version": 1, "id": identifier, "argv": argv, "cwd": str(cwd), "stdin_sha256": None,
                      "locks": locks, "policy_contract": policy_contract}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("worker failed before intent")
            return None
        with patch.object(gate_repair.gates.journal, "start_worker", side_effect=fail):
            first = gate_repair.gates.advance(self.project, self.contract, "api", kind="pre-review")
        self.assertEqual("running", first["status"], first)
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        state = workflow.history(self.run / "api")[-1][2]
        plan = json.loads(Path(state["gate_repair_plan_path"]).read_text())
        self.assertTrue(plan["gate_phase_id"].endswith("-retry-1"), plan)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        deadline, outcome = time.monotonic() + 120, {"status": "running"}
        while outcome["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            outcome = gate_repair.gates.advance(self.project, self.contract, "api", kind="pre-review")
            time.sleep(.02)
        self.assertEqual("pre-review-passed", outcome["status"], outcome)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.run / "operations" / (first["phase_id"] + "-worker-stderr")).write_text("tampered")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([PreReviewPreintentRepairTests("test_failed_check_after_launch_retry_is_repaired_and_audited")])
