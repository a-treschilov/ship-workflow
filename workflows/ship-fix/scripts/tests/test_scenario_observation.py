"""Scenario observations distinguish the reported symptom from launch failures."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


PATH = Path(__file__).resolve().parents[2] / "lib" / "scenario_observation.py"
spec = importlib.util.spec_from_file_location("scenario_observation", PATH)
observation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observation)


class ScenarioObservationTests(unittest.TestCase):
    def setUp(self):
        self.probe = {"argv": ["test-program", ""],
                      "failure": {"exit_code": 2, "stream": "stderr", "contains": "actual: wrong"},
                      "success": {"stream": "stdout", "contains": "actual: correct"}}

    def test_execute_observes_real_output_and_preserves_command_and_exit(self):
        self.probe["argv"] = [sys.executable, "-c", "import sys; print('actual: wrong', file=sys.stderr); sys.exit(2)"]
        with tempfile.TemporaryDirectory() as directory:
            result = observation.execute(self.probe, "before", directory, sanitize=lambda raw: raw.decode())
        self.assertEqual(("reproduced", 2), (result["status"], result["exit_code"]))
        self.assertIn("actual: wrong", result["stderr"])
        self.assertEqual(__import__("shlex").join(self.probe["argv"]), result["command"])

    def test_execute_never_reports_a_missing_executable_as_reproduced(self):
        with tempfile.TemporaryDirectory() as directory:
            self.probe["argv"] = [str(Path(directory) / "missing")]
            result = observation.execute(self.probe, "before", directory, sanitize=lambda raw: raw.decode())
        self.assertEqual("unavailable", result["status"])
        self.assertIsNone(result["exit_code"])
        self.assertTrue(result["launch_error"])

    def test_execute_records_a_real_signal_as_interrupted(self):
        self.probe["argv"] = [sys.executable, "-c", "import os,signal; os.kill(os.getpid(), signal.SIGTERM)"]
        with tempfile.TemporaryDirectory() as directory:
            result = observation.execute(self.probe, "before", directory, sanitize=lambda raw: raw.decode())
        self.assertEqual("interrupted", result["status"])
        self.assertLess(result["exit_code"], 0)

    def test_execution_classifies_only_the_output_that_will_be_retained(self):
        self.probe["argv"] = [sys.executable, "-c", "import sys; print('actual: wrong', file=sys.stderr); sys.exit(2)"]
        with tempfile.TemporaryDirectory() as directory:
            result = observation.execute(self.probe, "before", directory, sanitize=lambda raw: "[REDACTED]")
        self.assertEqual("unexpected-failure", result["status"])
        self.assertEqual("[REDACTED]", result["stderr"])

    def test_recorded_result_is_recomputed_from_retained_output_and_exact_command(self):
        self.probe["argv"] = [sys.executable, "-c", "import sys; print('actual: wrong', file=sys.stderr); sys.exit(2)"]
        with tempfile.TemporaryDirectory() as directory:
            result = observation.execute(self.probe, "before", directory, sanitize=lambda raw: raw.decode())
        self.assertEqual("reproduced", observation.verify_result(
            self.probe, "before", result, stdout=result["stdout"], stderr=result["stderr"]))
        with self.assertRaisesRegex(ValueError, "retained output"):
            observation.verify_result(self.probe, "before", result, stdout=result["stdout"], stderr="other failure")
        for key, replacement in (("exit_code", 1), ("command", "different"), ("status", "observed-success")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                changed = {**result, key: replacement}
                observation.verify_result(self.probe, "before", changed,
                                          stdout=result["stdout"], stderr=result["stderr"])
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            observation.verify_result(self.probe, "before", {"command": result["command"]}, stdout="", stderr="")

    def test_same_probe_observes_bug_then_corrected_behavior(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "result.txt").write_text("wrong")
            (root / "probe.py").write_text(
                "from pathlib import Path\nimport sys\n"
                "value = Path('result.txt').read_text()\n"
                "if value != 'correct':\n print('actual: ' + value, file=sys.stderr); sys.exit(2)\n"
                "print('actual: ' + value)\n")
            self.probe["argv"] = [sys.executable, "-I", "-B", "probe.py"]
            before = observation.execute(self.probe, "before", directory, sanitize=lambda raw: raw.decode())
            (root / "result.txt").write_text("correct")
            after = observation.execute(self.probe, "after", directory, sanitize=lambda raw: raw.decode())
        self.assertEqual(("reproduced", 2), (before["status"], before["exit_code"]))
        self.assertEqual(("observed-success", 0), (after["status"], after["exit_code"]))
        self.assertEqual(before["command"], after["command"])


if __name__ == "__main__":
    unittest.main()
