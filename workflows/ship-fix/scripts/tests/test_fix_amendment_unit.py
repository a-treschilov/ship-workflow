"""Validate additional criteria without preparing lifecycle artifacts."""

import copy
import unittest

from lifecycle_context import workflow


class FixAmendmentUnitTests(unittest.TestCase):
    def test_fix_amendment_criteria_preserve_contract_ids_and_repo_order(self):
        value = {
            "repos": ["api"],
            "criteria": [{"id": "fix.ac-1", "kind": "empirical", "mandatory": True, "repos": ["api"],
                          "requirement": "return correct result", "source": "original brief",
                          "verification": "assert observable output", "environment": "fixture", "data_scope": "null"}],
            "required_gates": {"api": [{"id": "gate.tests"}]},
            "pre_review_checks": {"api": [{"id": "early.tests"}]},
            "preflight_checks": {"api": [{"id": "env.runtime"}]},
            "prerequisites": [],
        }
        value["repos"].append("web")
        value["criteria"].append({**value["criteria"][0], "id": "web.local", "repos": ["web"]})
        criterion = copy.deepcopy(value["criteria"][0])
        criterion.update(id="additional.cross", repos=["api", "web"], assessment_repo="web")
        before = copy.deepcopy(value)
        workflow.validate_fix_amendment_criteria(value, [criterion])
        self.assertEqual(before, value)
        for changes in ({"id": value["criteria"][0]["id"]}, {"mandatory": False},
                        {"repos": ["api", "missing"]}, {"assessment_repo": "api"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                workflow.validate_fix_amendment_criteria(value, [{**criterion, **changes}])
