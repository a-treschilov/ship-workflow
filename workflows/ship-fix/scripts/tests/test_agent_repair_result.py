"""Validate structured review-repair handoffs."""

import importlib.util
import json
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_repair_result.py"
spec = importlib.util.spec_from_file_location("test_repair_result", MODULE)
result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(result)


class RepairResultTests(unittest.TestCase):
    def test_decodes_single_handoff_and_rejects_ambiguous_output(self):
        value = {"status": "done", "applied": "/run/applied.json", "capsule": "/run/draft.json"}
        payload = json.dumps(value)
        self.assertEqual(value, result.decode("```json\n" + payload + "\n```"))
        self.assertEqual(value, result.decode("Result:\n" + payload))
        with self.assertRaisesRegex(ValueError, "one handoff"):
            result.decode(payload + "\n" + payload)

    def test_success_requires_absolute_artifacts_but_blocker_does_not(self):
        self.assertEqual("blocked", result.decode('{"status":"blocked","reason":"Missing fixture"}')["status"])
        with self.assertRaisesRegex(ValueError, "absolute"):
            result.decode('{"status":"done","applied":"relative","capsule":"/run/draft.json"}')
        with self.assertRaisesRegex(ValueError, "matrix path"):
            result.decode('{"status":"done","applied":"/run/applied.json","capsule":"/run/draft.json","matrix":"relative"}')
        with self.assertRaisesRegex(ValueError, "status"):
            result.decode('{"status":[]}')


if __name__ == "__main__":
    unittest.main()
