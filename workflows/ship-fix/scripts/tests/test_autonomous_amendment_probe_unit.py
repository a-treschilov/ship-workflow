"""Amendment-check proposal parsing and command validation."""

import importlib.util
import json
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[2] / "lib/autonomous_amendment_probe.py"
spec = importlib.util.spec_from_file_location("amendment_probe_unit", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class ProbeDecodeTests(unittest.TestCase):
    def test_requires_exact_approved_criteria_and_argv(self):
        entry = {"criterion_id": "one", "argv": ["python3", "-m", "unittest"], "reason": "Exercise behavior"}
        self.assertEqual({"checks": [entry]}, probe.decode(json.dumps({"checks": [entry]}), {"one"}))
        for checks in ([], [entry, entry], [{**entry, "criterion_id": "other"}],
                       [{**entry, "argv": "python3 -m unittest"}], [{**entry, "argv": ["python3", "a\0b"]}]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                probe.decode(json.dumps({"checks": checks}), {"one"})

    def test_exact_approved_command_cannot_be_substituted(self):
        proposal = {"checks": [{"criterion_id": "one", "argv": ["python3", "-m", "unittest"], "reason": "Check"}]}
        self.assertEqual(proposal, probe.validate_commands(proposal, [{"id": "one", "argv": ["python3", "-m", "unittest"]}]))
        with self.assertRaises(ValueError):
            probe.validate_commands(proposal, [{"id": "one", "argv": ["python3", "-m", "pytest"]}])
