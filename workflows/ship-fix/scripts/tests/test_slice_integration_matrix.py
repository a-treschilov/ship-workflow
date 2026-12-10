"""A slice contribution is not proof of a complete repository criterion."""

import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[2] / "lib/slice_integration_matrix.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_integration_matrix", path)
integration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(integration)


class SliceIntegrationMatrixTests(unittest.TestCase):
    def setUp(self):
        self.value = {"run_id": "run-1", "criteria": [{"id": "c", "repos": ["api"], "mandatory": True}]}
        self.schedule = {"slices": [
            {"id": "a", "contributions": [{"criterion_id": "c", "part": "first"}]},
            {"id": "b", "contributions": [{"criterion_id": "c", "part": "second"}]}]}
        self.matrices = {identifier: {"run_id": "run-1", "repo": "api", "rows": [
            {"criterion_id": "c", "part": part, "assertion": "checked " + part,
             "status": "verified", "evidence_paths": ["slice-only-evidence"]}]}
            for identifier, part in (("a", "first"), ("b", "second"))}

    def test_partial_proof_never_becomes_whole_criterion_proof(self):
        result = integration.build(self.value, "api", self.schedule, self.matrices)
        row = result["criteria"][0]
        self.assertEqual("unverified", row["status"])
        self.assertEqual([], row["evidence_paths"])
        self.assertIn("a: first", row["implementation"])
        self.assertIn("b: checked second", row["assertion"])

    def test_missing_slice_or_contribution_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "do not match"):
            integration.build(self.value, "api", self.schedule, {"a": self.matrices["a"]})
        self.matrices["b"]["rows"] = []
        with self.assertRaisesRegex(ValueError, "omits"):
            integration.build(self.value, "api", self.schedule, self.matrices)

    def test_criterion_without_contributions_is_rejected(self):
        self.value["criteria"].append({"id": "missing", "repos": ["api"], "mandatory": True})
        with self.assertRaisesRegex(ValueError, "No accepted slice"):
            integration.build(self.value, "api", self.schedule, self.matrices)

    def test_historical_cache_is_scoped_and_reset_even_on_error(self):
        cache = {}
        self.assertIsNone(integration.historical_slice_cache())
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with integration.historical_gate_boundary(cache):
                self.assertIs(cache, integration.historical_slice_cache())
                with integration.historical_gate_boundary():
                    self.assertIs(cache, integration.historical_slice_cache())
                raise RuntimeError("interrupted")
        self.assertFalse(integration.historical_gate_boundary_active())
        self.assertIsNone(integration.historical_slice_cache())

    def test_audit_cache_does_not_enable_a_historical_gate_boundary(self):
        cache = {}
        with integration.historical_cache_scope(cache):
            self.assertIs(cache, integration.historical_slice_cache())
            self.assertFalse(integration.historical_gate_boundary_active())
            nested = {}
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with integration.historical_cache_scope(nested):
                    self.assertIs(nested, integration.historical_slice_cache())
                    raise RuntimeError("interrupted")
            self.assertIs(cache, integration.historical_slice_cache())
        self.assertIsNone(integration.historical_slice_cache())


if __name__ == "__main__":
    unittest.main()
