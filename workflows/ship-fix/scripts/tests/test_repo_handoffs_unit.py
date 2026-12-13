"""Supported cross-repository handoff shapes without filesystem access."""

import importlib.util
from pathlib import Path
import unittest

path = Path(__file__).resolve().parents[2] / "lib/repo_handoffs.py"
spec = importlib.util.spec_from_file_location("repo_handoffs_unit", path)
handoffs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoffs)


class HandoffUnitTests(unittest.TestCase):
    def test_supported_shared_criterion_requires_each_direct_handoff_and_known_contract_shape(self):
        value = {"initialize_all_repos": True, "repos": ["a", "b", "c"],
                 "telemetry_policy": {"agent_handoff_binding_required": True, "agent_implementation_required": True,
                                      "agent_checker_required": True, "cross_repo_checker_binding_required": True},
                 "repo_handoffs": [{"producer": "a", "consumer": "c"}, {"producer": "b", "consumer": "c"}],
                 "criteria": [{"id": "shared", "mandatory": True, "repos": ["a", "b", "c"], "assessment_repo": "c"}],
                 "cross_repo_contracts": [{"criterion_id": "shared"}]}
        self.assertTrue(handoffs.supports_autonomous(value))
        value["repo_handoffs"].pop()
        self.assertFalse(handoffs.supports_autonomous(value))
        value["repo_handoffs"].append({"producer": "b", "consumer": "c"})
        value["cross_repo_contracts"][0]["unimplemented"] = True
        self.assertFalse(handoffs.supports_autonomous(value))
        value["cross_repo_contracts"][0].pop("unimplemented")
        value["telemetry_policy"].pop("cross_repo_checker_binding_required")
        self.assertFalse(handoffs.supports_autonomous(value))
