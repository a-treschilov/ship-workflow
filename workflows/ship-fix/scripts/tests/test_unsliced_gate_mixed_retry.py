"""Unstarted and partial gate attempts compose into one audited repair."""

import hashlib
import json
import unittest
from unittest.mock import patch

from lifecycle_context import workflow
from autonomous_gate_repair_fixtures import gate_repair
from test_unsliced_gate_partial_reproduction import UnslicedGatePartialTests


class UnslicedGateMixedRetryTests(UnslicedGatePartialTests):
    def exercise_mixed(self, *, reverse):
        self.reviewed()
        self.prepare_partial_author()
        start = gate_repair.phase.agent_operation.start
        retired = []
        def intercept(directory, identifier):
            target = (identifier.endswith("-retry-1") if reverse else "-retry-" not in identifier)
            if not identifier.startswith("auto-gate-repair-") or not target:
                return start(directory, identifier)
            if identifier in retired:
                raise AssertionError("Retired worker relaunched")
            task = json.loads((directory / (identifier + "-task.json")).read_text())
            launch = {"schema_version": 1, "id": identifier, "argv": task["argv"], "cwd": task["cwd"],
                      "stdin_sha256": hashlib.sha256(task["prompt"].encode()).hexdigest(), "locks": task["locks"],
                      "policy_contract": task["contract_path"]}
            (directory / (identifier + "-worker-request.json")).write_text(json.dumps(launch))
            (directory / (identifier + "-worker-stderr")).write_text("worker failed before intent")
            retired.append(identifier)
            return None
        with patch.object(gate_repair.phase.agent_operation, "start", side_effect=intercept):
            result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual(1, len(retired))
        self.assertEqual("fixed\n", (self.repo / "source.txt").read_text())
        self.assertEqual(1, workflow.history(self.run / "api")[-1][2]["gate_fix_count"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_unstarted_then_partial(self):
        self.exercise_mixed(reverse=False)

    def test_partial_then_unstarted(self):
        self.exercise_mixed(reverse=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(UnslicedGateMixedRetryTests(name) for name in (
        "test_unstarted_then_partial", "test_partial_then_unstarted"))
