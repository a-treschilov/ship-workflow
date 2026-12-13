"""Isolated parsing decisions for gate-repair budget output."""

import importlib.util
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib" / "autonomous_gate_repair.py"
spec = importlib.util.spec_from_file_location("gate_repair_unit_subject", path)
gate_repair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate_repair)


class AutonomousGateRepairUnitTests(unittest.TestCase):
    def test_budget_output_accepts_only_the_known_cli_footer(self):
        self.assertEqual({"status": "valid"}, gate_repair.budget_output('{"status":"valid"}\nOK: review-budget\n'))
        with self.assertRaisesRegex(ValueError, "unexpected output"):
            gate_repair.budget_output('{"status":"valid"}\nextra')


if __name__ == "__main__":
    unittest.main()
