"""Check policy decisions without preparing an autonomous lifecycle project."""

import importlib.util
from pathlib import Path
import unittest

from lifecycle_context import workflow


path = Path(__file__).resolve().parents[2] / "lib" / "contract_rules.py"
spec = importlib.util.spec_from_file_location("contract_policy_unit", path)
rules = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rules)


class ContractPolicyUnitTests(unittest.TestCase):
    def setUp(self):
        self.value = {"schema_version": 2, "workflow": "fix", "run_id": "run",
                      "repos": ["api"], "repo_paths": {"api": "/repo"},
                      "autonomy": {"approved_by": "user", "user_authorization": "Run the approved scope",
                                   "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                                   "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                                   "technical_retries": 3, "deadline_seconds": 86400}}

    def validate(self):
        return rules.validate_contract_header(self.value, Path("/run/contract.json"),
                                              state=workflow.state, require=workflow.require, version=2)

    def test_repair_policy_must_be_boolean(self):
        value = {"schema_version": 2, "workflow": "fix", "run_id": "run",
                 "repos": ["api"], "repo_paths": {"api": "/repo"},
                 "telemetry_policy": {"repair_phase_required": True, "agent_repair_required": "yes"}}
        def validate():
            return rules.validate_contract_header(value, Path("/run/contract.json"),
                                                  state=workflow.state, require=workflow.require, version=2)
        with self.assertRaisesRegex(ValueError, "agent_repair_required must be boolean"):
            validate()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                value["telemetry_policy"]["agent_repair_required"] = enabled
                self.assertEqual(["api"], validate())

    def test_reviewer_policy_must_be_boolean(self):
        self.value["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": "yes"}
        with self.assertRaisesRegex(ValueError, "agent_review_required must be boolean"):
            self.validate()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.value["telemetry_policy"]["agent_review_required"] = enabled
                self.assertEqual(["api"], self.validate())

    def test_implementation_policy_must_be_boolean(self):
        self.value["telemetry_policy"] = {"repair_phase_required": True, "agent_implementation_required": "yes"}
        with self.assertRaisesRegex(ValueError, "agent_implementation_required must be boolean"):
            self.validate()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.value["telemetry_policy"]["agent_implementation_required"] = enabled
                self.assertEqual(["api"], self.validate())

    def test_non_git_inventory_policy_must_be_boolean(self):
        self.value["telemetry_policy"] = {"repair_phase_required": True, "non_git_inventory_required": "yes"}
        with self.assertRaisesRegex(ValueError, "non_git_inventory_required must be boolean"):
            self.validate()
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.value["telemetry_policy"]["non_git_inventory_required"] = enabled
                self.assertEqual(["api"], self.validate())

    def test_author_rotation_value_is_validated(self):
        self.value["author_rotation"] = "sometimes"
        with self.assertRaisesRegex(ValueError, "author_rotation"):
            self.validate()
        for rotation in ("resume", "capsule"):
            with self.subTest(rotation=rotation):
                self.value["author_rotation"] = rotation
                self.assertEqual(["api"], self.validate())
        del self.value["author_rotation"]
        self.assertEqual(["api"], self.validate())

    def test_slice_policy_requires_bound_author_and_independent_reviewer(self):
        self.value["telemetry_policy"] = {"repair_phase_required": True, "agent_slice_implementation_required": True}
        with self.assertRaisesRegex(ValueError, "operation-bound implementer and reviewer"):
            self.validate()
        self.value["telemetry_policy"]["agent_implementation_required"] = True
        self.value["telemetry_policy"]["agent_review_required"] = True
        self.assertEqual(["api"], self.validate())

    def test_preflight_recovery_budget_is_optional_nonnegative_integer(self):
        self.assertEqual(["api"], self.validate())
        for valid in (0, 2):
            with self.subTest(valid=valid):
                self.value["autonomy"]["preflight_recovery_retries"] = valid
                self.assertEqual(["api"], self.validate())
        for invalid in (True, -1, 1.5, "2"):
            with self.subTest(invalid=invalid):
                self.value["autonomy"]["preflight_recovery_retries"] = invalid
                with self.assertRaisesRegex(ValueError, "preflight_recovery_retries"):
                    self.validate()

    def test_recovery_budget_is_optional_nonnegative_integer(self):
        self.assertEqual(["api"], self.validate())
        for value in (0, 2):
            self.value["autonomy"]["recovery_retries"] = value
            self.assertEqual(["api"], self.validate())
        for value in (True, -1, 1.5, "2"):
            self.value["autonomy"]["recovery_retries"] = value
            with self.assertRaisesRegex(ValueError, "recovery_retries"):
                self.validate()

    def test_amendment_operation_binding_is_optional_true_only(self):
        self.assertEqual(["api"], self.validate())
        self.value["autonomy"]["amendment_operation_binding"] = True
        self.assertEqual(["api"], self.validate())
        for invalid in (False, 1, None, "true"):
            with self.subTest(invalid=invalid):
                self.value["autonomy"]["amendment_operation_binding"] = invalid
                with self.assertRaisesRegex(ValueError, "amendment_operation_binding"):
                    self.validate()

    def test_failed_check_intent_binding_is_optional_true_only(self):
        self.assertEqual(["api"], self.validate())
        self.value["autonomy"]["failed_check_intent_binding"] = True
        self.assertEqual(["api"], self.validate())
        for invalid in (False, 1, None, "true"):
            with self.subTest(invalid=invalid):
                self.value["autonomy"]["failed_check_intent_binding"] = invalid
                with self.assertRaisesRegex(ValueError, "failed_check_intent_binding"):
                    self.validate()

    def test_check_recovery_probe_is_validated_only_for_opted_in_contracts(self):
        def check(identifier):
            return {"id": identifier, "kind": "empirical", "verification": "check", "argv": ["check"]}
        value = {"autonomy": {"recovery_retries": 2}, "required_gates": {"api": [check("gate")]},
                 "pre_review_checks": {"api": [check("review")]},
                 "preflight_checks": {"api": [check("preflight")]}, "required_passes": {"api": ["logic"]}}
        entry = value["required_gates"]["api"][0]
        entry["recovery_probe"] = {"argv": ["health"], "unavailable_exit_code": 4}

        def validate():
            return rules.validate_contract_checks(value, ["api"], set(), state=workflow.state,
                unique_ids=workflow.unique_ids, store_file=None, guard_path=None, require_local_mode=None,
                check_command=workflow.check_command)

        validate()
        entry["recovery_probe"]["unavailable_exit_code"] = 0
        with self.assertRaisesRegex(ValueError, "unavailable_exit_code"):
            validate()
        del value["autonomy"]["recovery_retries"]
        validate()

    def test_cross_repo_checker_policy_requires_a_real_boolean_and_operation_bound_checker(self):
        self.value["telemetry_policy"] = {"repair_phase_required": True, "cross_repo_checker_binding_required": True}
        with self.assertRaisesRegex(ValueError, "operation-bound checker"):
            self.validate()
        self.value["telemetry_policy"]["agent_checker_required"] = True
        self.assertEqual(["api"], self.validate())
        self.value["telemetry_policy"]["cross_repo_checker_binding_required"] = "true"
        with self.assertRaisesRegex(ValueError, "cross_repo_checker_binding_required"):
            self.validate()

    def test_bound_plan_gap_policy_requires_checker_and_repair_telemetry(self):
        self.value["telemetry_policy"] = {"repair_phase_required": True, "agent_plan_gap_required": True}
        with self.assertRaisesRegex(ValueError, "operation-bound checker"):
            self.validate()
        self.value["telemetry_policy"]["agent_checker_required"] = True
        self.assertEqual(["api"], self.validate())
        self.value["telemetry_policy"]["agent_plan_gap_required"] = "true"
        with self.assertRaisesRegex(ValueError, "agent_plan_gap_required must be boolean"):
            self.validate()
