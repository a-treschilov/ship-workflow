"""Static inspection replies cannot invent checks or uncaptured sites."""

import copy
import importlib.util
import json
from pathlib import Path
import unittest


PATH = Path(__file__).resolve().parents[2] / "lib/static_check_result.py"
spec = importlib.util.spec_from_file_location("static_check_result", PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class StaticCheckResultTests(unittest.TestCase):
    def setUp(self):
        self.declared = [{"id": "static.config", "kind": "static"}, {"id": "static.docs", "kind": "static"}]
        self.sites = {"config.json", "docs/readme.md"}
        self.result = {"checks": [
            {"id": "static.config", "status": "passed", "assertion": "The required setting is enabled",
             "sites": ["config.json"], "reason": "The captured setting is true"},
            {"id": "static.docs", "status": "unverified", "assertion": "The guide describes the behavior",
             "sites": ["docs/readme.md"], "reason": "The guide does not describe the failure case"}]}

    def test_mixed_observations_preserve_unverified_status(self):
        decoded = module.decode(json.dumps(self.result), self.declared, self.sites)
        self.assertEqual(["passed", "unverified"], [item["status"] for item in decoded["checks"]])
        self.assertEqual(self.result, module.decode("```json\n" + json.dumps(self.result) + "\n```", self.declared, self.sites))

    def test_missing_duplicate_extra_and_uncaptured_claims_are_refused(self):
        variants = []
        variants.append({"checks": self.result["checks"][:1]})
        variants.append({"checks": [self.result["checks"][0], self.result["checks"][0]]})
        for key, replacement in (("id", "invented"), ("status", "pass"), ("sites", ["secret.txt"]),
                                 ("sites", []), ("sites", ["config.json", "config.json"]), ("reason", " ")):
            changed = copy.deepcopy(self.result)
            changed["checks"][0][key] = replacement
            variants.append(changed)
        for changed in variants:
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                module.decode(json.dumps(changed), self.declared, self.sites)

    def test_an_empirical_check_cannot_be_converted_to_static(self):
        declared = copy.deepcopy(self.declared)
        declared[0]["kind"] = "empirical"
        with self.assertRaisesRegex(ValueError, "declared static"):
            module.decode(json.dumps(self.result), declared, self.sites)

    def test_blocker_is_explicit_and_does_not_claim_a_pass(self):
        blocker = {"status": "blocked", "reason": "required source is unavailable"}
        self.assertEqual(blocker, module.decode(json.dumps(blocker), self.declared, self.sites))
        with self.assertRaises(ValueError):
            module.decode(json.dumps({"status": "blocked", "reason": ""}), self.declared, self.sites)


if __name__ == "__main__":
    unittest.main()
