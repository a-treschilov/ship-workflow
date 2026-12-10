"""A failed check after a plan-gap correction resumes the original slice author."""

import unittest
from unittest.mock import patch

import test_sliced_plan_gap_coordinator_real as coordinator

original_host = coordinator.gap_host_script


def gate_repair_host():
    code = original_host()
    condition = 'if prompt.startswith("Bound slice plan-gap repair inputs"):'
    assert condition in code
    code = code.replace(condition, 'if prompt.startswith(("Bound slice plan-gap repair inputs", "Bound slice gate repair inputs")):', 1)
    write = '(pathlib.Path(task["repo_path"])/filename).write_text(item+"2\\n")'
    assert write in code
    code = code.replace(write, '(pathlib.Path(task["repo_path"])/filename).write_text(item+("3\\n" if prompt.startswith("Bound slice gate repair inputs") else "2\\n"))', 1)
    old = '(pathlib.Path(bound["repo_path"])/"a.txt").read_text()!="a2\\n"'
    assert old in code
    return code.replace(old, '(pathlib.Path(bound["repo_path"])/"a.txt").read_text() not in ("a2\\n", "a3\\n")', 1)


class SlicedPlanGapGateRepairRealTests(coordinator.SlicedPlanGapCoordinatorRealTests):
    def test_failed_slice_check_is_repaired_and_run_completes(self):
        self.slice_check_code = "from pathlib import Path; assert Path('a.txt').read_text() != 'a2\\n', 'needs another fix'"
        with patch.object(coordinator, "gap_host_script", gate_repair_host):
            self.test_checker_gap_reopens_contributors_and_rechecks_to_completion()
        events = coordinator.workflow.history(self.run / "api")
        self.assertEqual(1, events[-1][2]["gate_fix_count"])
        self.assertEqual("a3\n", (self.repo / "a.txt").read_text())
        self.assertTrue(any(event.get("action") == "gate-fix" for _, _, event in
                            coordinator.workflow.history(self.run / "api/slices/a")))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SlicedPlanGapGateRepairRealTests("test_failed_slice_check_is_repaired_and_run_completes")])
