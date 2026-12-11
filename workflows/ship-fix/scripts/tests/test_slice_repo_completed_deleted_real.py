"""A completed repair can reconcile deletion of a uniquely owned initial file."""

from pathlib import Path
import unittest
from test_slice_repo_deleted_unregistered_real import SliceRepoDeletedUnregisteredRealTests
from test_slice_repo_git_deleted_unregistered_real import SliceRepoGitDeletedUnregisteredRealTests
from test_slice_recovery import workflow


class CompletedDeletionMixin:
    def test_completed_deletion_preserves_original_content(self):
        self.exercise_repo_recovery(automatic=True, retry_once="completed-deleted")
        self.assertFalse((self.repo / "a-new.txt").exists())
        record = workflow.history(self.run / "api")[0][2]
        backup = Path(record["baseline_dir"]) / "a-new.txt"
        self.assertEqual("original user content\n", backup.read_text())
        backup.write_text("tampered\n")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


class GitCompletedDeletionTests(CompletedDeletionMixin, SliceRepoGitDeletedUnregisteredRealTests):
    pass


class NonGitCompletedDeletionTests(CompletedDeletionMixin, SliceRepoDeletedUnregisteredRealTests):
    pass


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([cls("test_completed_deletion_preserves_original_content")
                               for cls in (GitCompletedDeletionTests, NonGitCompletedDeletionTests)])
