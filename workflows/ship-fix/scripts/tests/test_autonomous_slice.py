"""Selection of autonomous slice work from real lifecycle history."""

import importlib.util
import json
from pathlib import Path
import unittest

from slice_fixtures import SliceLifecycleFixture, workflow

path = Path(__file__).resolve().parents[2] / "lib/autonomous_slice.py"
spec = importlib.util.spec_from_file_location("ship_test_autonomous_slice", path)
slices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(slices)


class AutonomousSliceSelectionTests(SliceLifecycleFixture, unittest.TestCase):
    def selected(self):
        return slices.next_action(self.contract, self.c, "api", workflow=workflow)

    def test_selects_sequential_work_from_audited_history(self):
        self.assertEqual({"status": "ready", "slice_id": "a", "action": "implement"}, self.selected())
        self.accept("a", "a.txt")
        self.assertEqual({"status": "ready", "slice_id": "b", "action": "implement"}, self.selected())
        self.accept("b", "b.txt")
        self.assertEqual({"status": "ready", "action": "slice-gate"}, self.selected())

    def test_rejects_modified_slice_history(self):
        self.accept("a", "a.txt")
        state = self.run / "api/slices/a/state-1.json"
        state.write_text(state.read_text() + " ")
        with self.assertRaises(ValueError):
            self.selected()

    def test_refuses_to_dispatch_after_an_accepted_slice_source_changes(self):
        self.accept("a", "a.txt")
        (self.repo / "a.txt").write_text("unrecorded change\n")
        with self.assertRaisesRegex(ValueError, "Accepted slice source changed"):
            self.selected()
        (self.repo / "a.txt").unlink()
        with self.assertRaisesRegex(ValueError, "Accepted slice source changed"):
            self.selected()

    def test_selects_checks_review_and_acceptance_without_skipping(self):
        (self.repo / "a.txt").write_text("a1\n")
        self.move_slice("a", "implemented", ["a.txt"], author_agent_id="author-a",
                        matrix_path=self.slice_matrix("a"))
        self.assertEqual("pre-review", self.selected()["action"])
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.assertEqual("review", self.selected()["action"])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 1))
        self.assertEqual("accept", self.selected()["action"])

    def test_refuses_parallel_group_until_batch_dispatch_is_implemented(self):
        schedule = json.loads(Path(self.schedule).read_text())
        schedule["max_parallel"] = 2
        for item in schedule["slices"]:
            item["depends_on"] = []
            item["parallel_allowed"] = True
        Path(self.schedule).write_text(json.dumps(schedule))
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        self.assertEqual("blocked", self.selected()["status"])

    def test_existing_independent_slice_can_have_completed_before_an_earlier_one(self):
        schedule = json.loads(Path(self.schedule).read_text())
        schedule["slices"][1]["depends_on"] = []
        Path(self.schedule).write_text(json.dumps(schedule))
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        self.accept("b", "b.txt")
        self.assertEqual({"status": "ready", "slice_id": "a", "action": "implement"}, self.selected())
