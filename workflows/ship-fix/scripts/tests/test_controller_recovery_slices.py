"""Controller recovery budgets observe actual slice lifecycle progress."""

import importlib.util
from pathlib import Path
import unittest

from slice_fixtures import SliceLifecycleFixture, workflow


HERE = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("ship_test_controller_recovery", HERE / "controller_recovery.py")
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)
spec = importlib.util.spec_from_file_location("ship_test_controller_journal", HERE / "operation_journal.py")
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)


class ControllerRecoverySliceTests(SliceLifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root, self.run, self.repo = self.root.resolve(), self.run.resolve(), self.repo.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.schedule = str(Path(self.schedule).resolve())
        self.c["slice_schedules"]["api"]["path"] = self.schedule
        self.save("contract.json", self.c)

    def test_slice_state_changes_the_anchor_but_source_drift_does_not(self):
        self.whole_repo_move("initialized")
        proof = self.evidence("env.runtime", "static", source=self.cap(["a.txt", "b.txt"]))
        self.whole_repo_move("ready", preflight_path=self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof])))
        digest = workflow.sha(self.contract)
        before = recovery.state_anchor(self.contract, digest, workflow=workflow, journal=journal)
        self.accept("a", "a.txt")
        after = recovery.state_anchor(self.contract, digest, workflow=workflow, journal=journal)
        self.assertNotEqual(before, after)
        self.assertEqual({None, "a"}, {item["slice_id"] for item in after["states"]})
        (self.repo / "a.txt").write_text("unrecorded change\n")
        self.assertEqual(after, recovery.state_anchor(self.contract, digest, workflow=workflow, journal=journal))


if __name__ == "__main__":
    unittest.main()
