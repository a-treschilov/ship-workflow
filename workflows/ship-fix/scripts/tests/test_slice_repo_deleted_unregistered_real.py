"""Recognized deletion retains the user's original bytes and immutable evidence."""

from pathlib import Path
import unittest
from test_slice_repo_existing_unregistered_real import SliceRepoExistingUnregisteredRealTests
from test_slice_recovery import workflow


class SliceRepoDeletedUnregisteredRealTests(SliceRepoExistingUnregisteredRealTests):
    def test_deleted_unregistered_file_is_adopted_with_preserved_baseline(self):
        self.exercise_repo_recovery(automatic=True, retry_once="deleted")
        self.assertFalse((self.repo / "a-new.txt").exists())
        record = workflow.history(self.run / "api")[0][2]
        backup = Path(record["baseline_dir"]) / "a-new.txt"
        self.assertEqual("original user content\n", backup.read_text())
        backup.write_text("tampered\n")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoDeletedUnregisteredRealTests(
        "test_deleted_unregistered_file_is_adopted_with_preserved_baseline")])
