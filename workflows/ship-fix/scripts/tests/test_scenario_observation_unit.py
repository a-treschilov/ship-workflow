"""Isolated validation and classification of scenario observations."""

import copy
import importlib.util
from pathlib import Path
import unittest

PATH = Path(__file__).resolve().parents[2] / "lib" / "scenario_observation.py"
spec = importlib.util.spec_from_file_location("scenario_observation", PATH)
observation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observation)


class ScenarioObservationUnitTests(unittest.TestCase):
    def setUp(self):
        self.probe = {"argv": ["test-program", ""],
                      "failure": {"exit_code": 2, "stream": "stderr", "contains": "actual: wrong"},
                      "success": {"stream": "stdout", "contains": "actual: correct"}}

    def classify(self, boundary, code, stdout="", stderr="", **kwargs):
        return observation.classify(self.probe, boundary, exit_code=code, stdout=stdout, stderr=stderr, **kwargs)

    def test_reproduction_requires_the_declared_exit_and_the_actual_symptom(self):
        self.assertEqual("reproduced", self.classify("before", 2, stderr="actual: wrong\n"))
        self.assertEqual("unexpected-failure", self.classify("before", 1, stderr="actual: wrong\n"))
        self.assertEqual("unexpected-failure", self.classify("before", 2, stderr="dependency unavailable"))
        self.assertEqual("unexpected-failure", self.classify("before", 2, stdout="actual: wrong"))
        self.assertEqual("not-reproduced", self.classify("before", 0, stderr="actual: wrong"))

    def test_launch_failure_timeout_and_signal_do_not_reproduce(self):
        self.assertEqual("unavailable", self.classify("before", None, stderr="actual: wrong", launch_error="ENOENT"))
        self.assertEqual("unavailable", self.classify("before", None, stderr="actual: wrong", timed_out=True))
        self.assertEqual("interrupted", self.classify("before", -9, stderr="actual: wrong"))
        with self.assertRaisesRegex(ValueError, "cannot have an exit code"):
            self.classify("before", 2, stderr="actual: wrong", launch_error="ENOENT")

    def test_shell_launch_failure_is_not_a_reproduction(self):
        self.probe.pop("argv")
        self.probe["command"] = "missing-program"
        for code in (126, 127):
            self.probe["failure"]["exit_code"] = code
            self.assertEqual("unavailable", self.classify("before", code, stderr="actual: wrong"))
        self.probe["failure"]["exit_code"] = 137
        self.assertEqual("unavailable", self.classify("before", 137, stderr="actual: wrong"))

    def test_after_requires_success_and_any_declared_observation(self):
        self.assertEqual("observed-success", self.classify("after", 0, stdout="actual: correct"))
        self.assertEqual("unverified", self.classify("after", 0, stdout="different output"))
        self.assertEqual("failed", self.classify("after", 2, stdout="actual: correct"))
        del self.probe["success"]
        self.assertEqual("observed-success", self.classify("after", 0))

    def test_dependency_observation_requires_an_explicit_unavailable_exit(self):
        self.probe["recovery_probe"] = {"argv": ["health-check"], "unavailable_exit_code": 3}
        self.assertEqual(self.probe, observation.validate(self.probe))
        self.probe["recovery_probe"]["unavailable_exit_code"] = 0
        with self.assertRaisesRegex(ValueError, "unavailable_exit_code"):
            observation.validate(self.probe)

    def test_invalid_or_ambiguous_probe_is_rejected(self):
        mutations = [
            {"argv": []}, {"argv": ["program", "\0"]}, {"command": "echo injected"},
            {"failure": {"exit_code": 0, "stream": "stderr", "contains": "wrong"}},
            {"failure": {"exit_code": True, "stream": "stderr", "contains": "wrong"}},
            {"failure": {"exit_code": 2, "stream": "stderr", "contains": "  "}},
            {"success": {"stream": "combined", "contains": "correct"}},
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                value = copy.deepcopy(self.probe)
                value.update(mutation)
                with self.assertRaises(ValueError):
                    observation.validate(value)


if __name__ == "__main__":
    unittest.main()
