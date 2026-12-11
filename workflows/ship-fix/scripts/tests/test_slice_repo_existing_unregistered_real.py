"""A recognized existing file keeps its pre-run baseline after recovery."""

import hashlib
import json
import unittest
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests


class SliceRepoExistingUnregisteredRealTests(SliceRepoRealDispatchTests):
    def prepare_run(self, **kwargs):
        (self.repo / "a-new.txt").write_text("original user content\n")
        return super().prepare_run(**{**kwargs, "expanded_slice_scope": True, "complete_inventory": True})

    def test_existing_unregistered_file_keeps_original_baseline(self):
        self.exercise_repo_recovery(automatic=True, retry_once="unregistered")
        self.assertEqual("partial new\n", (self.repo / "a-new.txt").read_text())
        records = list((self.run / "api/slices/a/repo-review-repair").glob("*/evidence/adoptions/*.json"))
        self.assertEqual(1, len(records))
        original = hashlib.sha256(b"original user content\n").hexdigest()
        self.assertEqual(original, json.loads(records[0].read_text())["baseline"]["state"]["sha256"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoExistingUnregisteredRealTests(
        "test_existing_unregistered_file_keeps_original_baseline")])
