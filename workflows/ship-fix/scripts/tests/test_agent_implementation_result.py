"""Validate author handoff decoding without trusting ambiguous output."""

import importlib.util
import json
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_implementation_result.py"
spec = importlib.util.spec_from_file_location("test_implementation_result", MODULE)
result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(result)


class ImplementationResultTests(unittest.TestCase):
    def test_decodes_single_fenced_or_embedded_handoff(self):
        value = {"status": "done", "matrix": "/run/evidence/matrix/1.json", "capsule": "/run/evidence/draft.json"}
        payload = json.dumps(value)
        self.assertEqual(value, result.decode("```json\n" + payload + "\n```"))
        self.assertEqual(value, result.decode("Completed.\n" + payload + "\nEnd."))

    def test_rejects_ambiguous_or_incomplete_success(self):
        value = '{"status":"done","matrix":"/run/m.json","capsule":"/run/c.json"}'
        with self.assertRaisesRegex(ValueError, "one handoff"):
            result.decode(value + "\n" + value)
        with self.assertRaisesRegex(ValueError, "absolute"):
            result.decode('{"status":"done","matrix":"relative","capsule":"/run/c.json"}')
        with self.assertRaisesRegex(ValueError, "status"):
            result.decode('{"status":"completed"}')

    def test_blocker_does_not_require_success_artifacts(self):
        self.assertEqual("blocked", result.decode('{"status":"blocked","reason":"Missing fixture"}')["status"])

    def test_only_amendments_effective_at_the_ready_state_are_bound(self):
        value = {"_amendments": [{"path": "/ship-before.json", "sha256": "a"},
                                 {"path": "/ship-after.json", "sha256": "b"}],
                 "_fix_amendments": [{"path": "/fix-before.json", "sha256": "c", "at": "2026-01-01T10:00:00Z"},
                                     {"path": "/fix-after.json", "sha256": "d", "at": "2026-01-01T12:00:00Z"}]}
        previous = {"at": "2026-01-01T11:00:00Z", "artifact_hashes": {"/ship-before.json": "a"}}
        self.assertEqual([{"path": "/ship-before.json", "sha256": "a"},
                          {"path": "/fix-before.json", "sha256": "c"}],
                         result.effective_amendments(value, previous))


if __name__ == "__main__":
    unittest.main()
