"""An unsubmitted plan-gap author preserves partial source and checker evidence."""

import unittest
import time
from unittest.mock import patch

import autonomous_gate_repair_fixtures as gate_tests
from test_unsliced_gate_partial_reproduction import UnslicedGatePartialTests


class UnslicedPlanGapPartialTests(UnslicedGatePartialTests):
    def test_partial_plan_gap_is_retried_and_independently_audited(self):
        original = self.executable.read_text()
        self.prepare_partial_author()
        script = self.executable.read_text().replace("gate-author", "plan-gap-author")
        self.executable.write_text(original)
        advance_gate = gate_tests.gate_repair.gates.advance
        def wait_for_gate(*args, **kwargs):
            deadline = time.monotonic() + 600
            result = advance_gate(*args, **kwargs)
            while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                time.sleep(.1)
                result = advance_gate(*args, **kwargs)
            return result
        with patch.object(gate_tests, "gate_repair_script", return_value=script), \
             patch.object(gate_tests.gate_repair.gates, "advance", side_effect=wait_for_gate):
            self.exercise_plan_gap_repair_is_bound_to_checker_and_charged_to_review_budget()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([UnslicedPlanGapPartialTests("test_partial_plan_gap_is_retried_and_independently_audited")])
