"""Analyzer configuration decisions that do not need historical run files."""

import importlib.util
from pathlib import Path
import unittest

HERE = Path(__file__).resolve()
INSTALLED = HERE.parents[4].name == ".agents"
ROOT = HERE.parents[5] if INSTALLED else HERE.parents[4]
SKILLS = ROOT / (".agents/skills" if INSTALLED else "skills")
spec = importlib.util.spec_from_file_location("contract_unit_analyzer", SKILLS / "ship-analyze/analyze.py")
analyzer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(analyzer)


class AnalyzerCompatibilityUnitTests(unittest.TestCase):
    def test_new_frontend_gates_are_recognized(self):
        self.assertIn("npm run test:ci", analyzer.GATE_COMMANDS)
        self.assertIn("npm run build", analyzer.GATE_COMMANDS)
