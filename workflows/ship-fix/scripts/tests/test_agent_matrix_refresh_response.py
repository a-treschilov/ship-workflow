"""The matrix refresh must never invent or certify requirements."""

import importlib.util
import json
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib" / "agent_matrix_refresh_response.py"
spec = importlib.util.spec_from_file_location("matrix_refresh_response", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class MatrixRefreshResponseTests(unittest.TestCase):
    def test_missing_implementation_is_mapped_without_claiming_verification(self):
        fields = ("contract_path", "repo", "repo_path", "state_path", "state_sha256", "source_manifest",
                  "matrix_path", "matrix_sha256", "amendment_sha256s", "missing_criteria", "read_excludes")
        context = {field: field for field in fields}
        self.assertIn("If the requirement is not implemented", module.prompt(context))
        self.assertIn("do not invent source locations", module.prompt(context))
        self.assertNotIn("If the requirement is not implemented", module.prompt(context, legacy=True))
        self.assertEqual((module.prompt(context), module.prompt(context, legacy=True)), module.accepted_prompts(context))
        row = {"criterion_id": "added", "implementation": "Not implemented", "assertion": "new behavior",
               "reason": "No implementation found"}
        result = module.decode(json.dumps({"rows": [row]}), {"added"})
        self.assertEqual(("unverified", []), (result[0]["status"], result[0]["evidence_paths"]))

    def test_only_missing_required_additions_are_eligible(self):
        original = {"id": "original", "repos": ["api"], "mandatory": True}
        added = {"id": "added", "repos": ["api"], "mandatory": True}
        elsewhere = {"id": "elsewhere", "repos": ["web"], "mandatory": True}
        value = {"criteria": [original, added, elsewhere], "_fix_amendments": [{"criteria": [added, elsewhere]}]}
        self.assertEqual(["added"], module.missing(value, "api", {"criteria": [{"criterion_id": "original"}]}))
        with self.assertRaisesRegex(ValueError, "original requirement"):
            module.missing(value, "api", {"criteria": []})

    def test_preserves_existing_evidence_and_leaves_added_row_unverified(self):
        row = {"criterion_id": "added", "implementation": "src/a.py", "assertion": "handles input", "reason": "inspected"}
        rows = module.decode(json.dumps({"rows": [row]}), {"added"})
        base = {"criteria": [{"criterion_id": "old", "evidence_paths": ["sealed"]}]}
        result = module.extend(base, rows)
        self.assertEqual(result["criteria"][0], base["criteria"][0])
        self.assertEqual(("unverified", []), (result["criteria"][1]["status"], result["criteria"][1]["evidence_paths"]))

    def test_rejects_unapproved_missing_duplicate_and_forged_proof(self):
        row = {"criterion_id": "added", "implementation": "src/a.py", "assertion": "handles input", "reason": "inspected"}
        for rows in ([], [row, row], [{**row, "criterion_id": "other"}], [{**row, "status": "verified"}],
                     [{**row, "evidence_paths": ["invented"]}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                module.decode(json.dumps({"rows": rows}), {"added"})
        decoded = module.decode(json.dumps({"rows": [row]}), {"added"})
        with self.assertRaises(ValueError):
            module.extend({"criteria": [{"criterion_id": "added"}]}, decoded)
