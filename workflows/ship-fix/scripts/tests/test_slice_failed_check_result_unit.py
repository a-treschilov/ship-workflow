"""Reject check attribution that cannot be traced to captured failure and source."""

import copy
import importlib.util
import json
from pathlib import Path
import unittest


spec = importlib.util.spec_from_file_location("slice_failed_check_result", Path(__file__).resolve().parents[2]
                                              / "lib" / "slice_failed_check_result.py")
result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(result)


class SliceFailedCheckResultTests(unittest.TestCase):
    def setUp(self):
        self.failures = {"gate.tests": "/run/gate-tests.log", "gate.lint": "/run/gate-lint.log"}
        self.sites = {"src/core.py", "src/api.py"}
        self.value = {"checks": [
            {"check_id": "gate.tests", "status": "attributed", "paths": ["src/core.py"],
             "assertion": "The failure identifies this changed code", "sites": ["/run/gate-tests.log", "src/core.py"]},
            {"check_id": "gate.lint", "status": "unverified", "paths": [],
             "assertion": "The log does not identify a source file", "sites": ["/run/gate-lint.log"]},
        ]}

    def decode(self, value):
        return result.decode(json.dumps(value), self.failures, self.sites)

    def test_exact_observations_and_explicit_blocker(self):
        self.assertEqual(self.value, self.decode(self.value))
        self.assertEqual({"status": "blocked", "reason": "Logs are inconclusive"},
                         self.decode({"status": "blocked", "reason": "Logs are inconclusive"}))

    def test_wrong_log_uncaptured_source_and_uncited_paths_are_rejected(self):
        for mutation in ({"sites": ["/run/gate-lint.log", "src/core.py"]},
                         {"paths": ["secret.txt"]}, {"sites": ["/run/gate-tests.log"]},
                         {"paths": []}, {"sites": ["/run/gate-tests.log", "src/core.py", "src/core.py"]}):
            value = copy.deepcopy(self.value)
            value["checks"][0].update(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.decode(value)

    def test_incomplete_duplicate_and_invented_check_is_rejected(self):
        for checks in ([self.value["checks"][0]], [self.value["checks"][0]] * 2,
                       [{**self.value["checks"][0], "check_id": "gate.other"}, self.value["checks"][1]]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                self.decode({"checks": checks})

    def test_unverified_cannot_name_an_owner_path(self):
        value = copy.deepcopy(self.value)
        value["checks"][1].update(paths=["src/api.py"], sites=["/run/gate-lint.log", "src/api.py"])
        with self.assertRaises(ValueError):
            self.decode(value)


if __name__ == "__main__":
    unittest.main()
