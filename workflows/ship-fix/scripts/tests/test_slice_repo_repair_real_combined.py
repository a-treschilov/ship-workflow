from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests
import unittest

class SliceRepoCombinedTests(SliceRepoRealDispatchTests):
    def test_multiowner_followup(self):
        self.exercise_repo_recovery(automatic=True, multiple=True, slice_followup=True)

def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoCombinedTests("test_multiowner_followup")])
