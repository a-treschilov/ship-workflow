"""Plan-gap repair inherits the approved run and cannot widen slice scopes."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

path = Path(__file__).resolve().parents[2] / "lib/slice_plan_gap_authorization.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_plan_gap_authorization", path)
authorization = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authorization)


class SlicePlanGapAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.value = {"run_id": "r", "autonomy": {"approved_by": "user", "user_authorization": "run plan",
                      "approved_at": "2026-01-01"}}
        self.route = {"status": "ready", "state_path": "/run/state", "state_sha256": "state-sha",
                      "contract_sha256": "contract-sha", "schedule_path": "/run/schedule",
                      "schedule_sha256": "schedule-sha", "assessment_path": "/run/gap",
                      "assessment_sha256": "gap-sha", "accepted_slices": {
                          "a": {"path": "/run/a", "sha256": "a-sha", "author_agent_id": "author-a"},
                          "b": {"path": "/run/b", "sha256": "b-sha", "author_agent_id": "author-b"}},
                      "edited_slices": ["a"], "dependent_slices": ["b"], "execution_order": ["a", "b"],
                      "criterion_slices": {"c1": ["a"]}}
        self.workflow = Mock()
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        self.workflow.require.side_effect = require
        self.workflow.VERSION = 2
        self.workflow.timestamp.side_effect = lambda value: value
        self.workflow.guarded_load.return_value = {"at": "2026-02-01", "source_manifest": "/run/source",
                                                   "artifact_hashes": {"/run/source": "source-sha"}}
        self.workflow.guarded_sha.return_value = "source-sha"
        self.workflow.state.digest.return_value = "autonomy-sha"
        self.workflow.checked_slice_schedule.return_value = ({"slices": [
            {"id": "a", "write_scope": ["src/a/**"]}, {"id": "b", "write_scope": ["src/b/**"]}]},
            {"schedule_sha256": "schedule-sha"})

    def derive(self):
        return authorization.derive("/run/contract.json", self.value, "api", "/run/routing", "routing-sha",
                                    self.route, workflow=self.workflow)

    def test_only_contributors_receive_their_approved_scope_and_original_author(self):
        result = self.derive()
        self.assertEqual({"a": ["src/a/**"]}, result["write_scopes"])
        self.assertEqual("author-a", result["starting_slices"]["a"]["author_agent_id"])
        self.assertEqual(["b"], result["recertify_slices"])
        self.assertEqual("gap-sha", result["assessment_sha256"])

    def test_missing_user_authorization_and_changed_source_are_rejected(self):
        self.value["autonomy"]["approved_by"] = "agent"
        with self.assertRaisesRegex(ValueError, "original autonomous authorization"):
            self.derive()
        self.value["autonomy"]["approved_by"] = "user"
        self.workflow.guarded_sha.return_value = "changed"
        with self.assertRaisesRegex(ValueError, "does not seal its source"):
            self.derive()


if __name__ == "__main__":
    unittest.main()
