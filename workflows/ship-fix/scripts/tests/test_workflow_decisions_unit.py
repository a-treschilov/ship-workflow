"""Lifecycle selection decisions without run artifacts."""

from pathlib import Path
import unittest

from lifecycle_context import workflow


class WorkflowDecisionUnitTests(unittest.TestCase):
    def test_capped_context_skips_amendment_registration_events(self):
        events = [(1, Path("state-1.json"), {"status": "needs-fix"}),
                  (2, Path("state-2.json"), {"status": "capped"}),
                  (3, Path("state-3.json"), {"status": "capped", "fix_requirement_amendment_applied": True})]
        self.assertEqual("needs-fix", workflow.prior_lifecycle_event(events)[2]["status"])
        self.assertEqual(Path("state-1.json"), workflow.prior_lifecycle_event(events)[1])

    def test_deferred_cross_repo_assessment_preserves_local_and_legacy_requirements(self):
        local_a = {"id": "a.local", "mandatory": True, "repos": ["a"]}
        local_b = {"id": "b.local", "mandatory": True, "repos": ["b"]}
        cross = {"id": "cross", "mandatory": True, "repos": ["a", "b"]}
        value = {"criteria": [local_a, local_b, cross]}
        self.assertEqual(["a.local", "cross"], [x["id"] for x in workflow.criteria_for(value, "a")])
        cross["assessment_repo"] = "b"
        self.assertEqual(["a.local"], [x["id"] for x in workflow.criteria_for(value, "a")])
        self.assertEqual(["b.local", "cross"], [x["id"] for x in workflow.criteria_for(value, "b")])
