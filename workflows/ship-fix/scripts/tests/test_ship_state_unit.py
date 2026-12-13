"""Review and applied-result validation without a repository fixture."""

import unittest

from state_fixtures import finding, state


class StateValidationUnitTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {"fingerprint": "fixture-source"}

    def review(self, entries=None, round_number=1):
        return {"repo": "api", "round": round_number, "source_fingerprint": self.manifest["fingerprint"],
                "coverage": {"read": ["source.txt"], "skipped": []},
                "findings": [finding()] if entries is None else entries}

    def test_duplicate_and_stale_findings_are_rejected(self):
        for review in (self.review([finding(), finding()]),
                       {**self.review(), "source_fingerprint": "old"}):
            with self.assertRaises(ValueError):
                state.findings(review, "api", 1, self.manifest)
        state.findings(self.review([]), "api", 1, self.manifest)

    def test_carry_forward_ids_and_new_maximum(self):
        previous = self.review([finding("api-8")])
        current = self.review([finding("api-8", "regressed"), finding("api-9")], 2)
        state.findings(current, "api", 2, self.manifest, [previous])
        for entry in (finding("api-8"), finding("api-2"), finding("api-10", "recurring")):
            with self.assertRaises(ValueError):
                state.findings(self.review([entry], 2), "api", 2, self.manifest, [previous])

    def test_incomplete_or_duplicate_applied_results_are_rejected(self):
        good = {"round": 1, "applied": [{"id": "api-1", "verified": "Relevant assertion passed"}],
                "failed": [], "skipped": []}
        state.applied(good, self.review())
        for result in ({**good, "applied": []},
                       {**good, "skipped": [{"id": "api-1", "reason": "duplicated"}]},
                       {**good, "round": 2}):
            with self.assertRaises(ValueError):
                state.applied(result, self.review())
