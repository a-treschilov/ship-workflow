"""Git worktree protection must preserve source-bound cross-repository handoffs."""

import subprocess
import unittest
from test_git_initial_author_reconciliation_real import GitInitialAuthorReconciliationTests


class GitWorktreeHandoffTests(GitInitialAuthorReconciliationTests):
    handoff_timeout = 1200

    def prepare_handoff_consumer(self, consumer):
        def git(*args):
            subprocess.run(["git", "-C", str(consumer), *args], check=True, capture_output=True)
        git("init", "-q")
        git("add", "--", "source.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def test_git_producer_and_consumer_complete_bound_handoff(self):
        self.exercise_auto_completes_consumer_handoff(cross=True)

    def test_git_consumer_reconciles_scope_without_losing_handoff(self):
        self.handoff_scope_retry = True
        self.exercise_auto_completes_consumer_handoff(cross=True)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitWorktreeHandoffTests(name) for name in
        ("test_git_producer_and_consumer_complete_bound_handoff", "test_git_consumer_reconciles_scope_without_losing_handoff"))
