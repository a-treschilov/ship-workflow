"""A failed dependency recheck must bind the original accepted slice and authority."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from lifecycle_context import workflow as real_workflow


PATH = Path(__file__).resolve().parents[2] / "lib" / "slice_dependency_failure.py"
SPEC = importlib.util.spec_from_file_location("slice_dependency_failure_test", PATH)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
RECOVERY_SPEC = importlib.util.spec_from_file_location("slice_dependency_recovery_test", PATH.with_name("slice_plan_gap_recovery.py"))
recovery = importlib.util.module_from_spec(RECOVERY_SPEC)
RECOVERY_SPEC.loader.exec_module(recovery)
FAILURE_SPEC = importlib.util.spec_from_file_location("slice_dependency_gate_failure_test", PATH.with_name("slice_gate_failure.py"))
failure = importlib.util.module_from_spec(FAILURE_SPEC)
FAILURE_SPEC.loader.exec_module(failure)


class DependencyFailureBindingTests(unittest.TestCase):
    def setUp(self):
        self.state = Path("/run/repo/slices/b/state-4.json")
        self.auth = {"recertify_slices": ["b"], "write_scopes": {}, "previous_state_sha256": "repository-sha",
                     "starting_slices": {"b": {"state_path": str(self.state), "state_sha256": "slice-sha"}}}
        self.reserved = {"authorization": self.auth,
                         "record": {"authorization_path": "/run/auth.json", "authorization_sha256": "auth-sha"}}
        self.checkpoint = {"mode": "dependency-recheck", "previous_state_path": str(self.state),
                           "previous_state_sha256": "slice-sha", "authorization_path": "/run/auth.json",
                           "authorization_sha256": "auth-sha"}
        def require(condition, message):
            if not condition:
                raise ValueError(message)
        self.workflow = SimpleNamespace(pending_slice_plan_gap=lambda *args: self.reserved, require=require,
            pending_slice_failed_check=lambda *args: None, read_policy=lambda value: (),
            helper_contract_binding=lambda path, policy, expected: (policy, expected),
            with_read_policy=lambda value, policy: {**value, "_read_policy": policy},
            history=lambda *args: [(4, self.state, {"status": "accepted"})],
            guarded_sha=lambda path, value: "slice-sha" if path == self.state else "checkpoint-sha",
            guarded_load=lambda path, value: self.checkpoint,
            guarded_resolve=lambda path, value: path, guard_path=lambda path, value: None,
            verify_slice_plan_gap_checkpoint=lambda *args: self.checkpoint)

    def resolve(self):
        return module.active_checkpoint("/run/contract.json", {}, "repo", "b", self.state, workflow=self.workflow)

    def test_binds_authorized_dependency_to_its_sealed_checkpoint(self):
        result = self.resolve()
        self.assertEqual("/run/repo/plan-gap-checkpoints/repository-sha/b.json", result["path"])
        self.assertEqual("checkpoint-sha", result["sha256"])

    def test_rejects_substituted_authority_and_non_dependent_slice(self):
        self.checkpoint["authorization_sha256"] = "foreign"
        with self.assertRaisesRegex(ValueError, "differs from its authority"):
            self.resolve()
        self.checkpoint["authorization_sha256"] = "auth-sha"
        self.auth["recertify_slices"] = []
        with self.assertRaisesRegex(ValueError, "not an authorized dependency"):
            self.resolve()

    def test_rejects_a_changed_or_no_longer_accepted_slice(self):
        self.workflow.history = lambda *args: [(5, Path("/run/repo/slices/b/state-5.json"), {"status": "accepted"})]
        with self.assertRaisesRegex(ValueError, "no longer binds"):
            self.resolve()
        self.workflow.history = lambda *args: [(4, self.state, {"status": "needs-fix"})]
        with self.assertRaisesRegex(ValueError, "no longer binds"):
            self.resolve()

    def test_failed_check_binds_checkpoint_to_author_and_reservation(self):
        self.auth.update(kind="autonomous-slice-failed-check-v2", execution_order=["b"])
        self.auth["starting_slices"]["b"]["author_agent_id"] = "original-author"
        self.reserved.update(reference={"path": "/run/auth.json", "sha256": "auth-sha"},
                             path="/run/repo/state-3.json", sha256="reservation-sha")
        self.checkpoint.update(reservation_path=self.reserved["path"], reservation_sha256="reservation-sha")
        self.workflow.pending_slice_failed_check = lambda *_: self.reserved
        self.workflow.history = lambda *_: [(4, self.state, {"status": "accepted", "author_agent_id": "original-author"})]
        self.workflow._load_internal = lambda _: SimpleNamespace(verify_current=lambda *_: self.checkpoint)
        result = self.resolve()
        self.assertEqual("/run/repo/failed-check-checkpoints/repository-sha/b.json", result["path"])
        self.checkpoint["reservation_sha256"] = "foreign"
        with self.assertRaisesRegex(ValueError, "differs from its authority"):
            self.resolve()
        self.checkpoint["reservation_sha256"] = "reservation-sha"
        self.workflow.history = lambda *_: [(4, self.state, {"status": "accepted", "author_agent_id": "other"})]
        with self.assertRaisesRegex(ValueError, "no longer binds"):
            self.resolve()

    def test_failed_check_helpers_are_not_loaded_under_read_policy(self):
        self.workflow.read_policy = lambda *_: (("/private", ("file",)),)
        self.workflow.pending_slice_failed_check = lambda *_: self.fail("unsupported helper was loaded")
        self.assertEqual("checkpoint-sha", self.resolve()["sha256"])

    def test_failed_check_rejoins_only_the_same_sealed_dependency(self):
        self.auth.update(kind="autonomous-slice-failed-check-v2", execution_order=["b"])
        self.auth["starting_slices"]["b"]["author_agent_id"] = "original-author"
        self.reserved.update(reference={"path": "/run/auth.json", "sha256": "auth-sha"},
                             path="/run/repo/state-3.json", sha256="reservation-sha")
        self.checkpoint.update(reservation_path=self.reserved["path"], reservation_sha256="reservation-sha")
        self.workflow.pending_slice_failed_check = lambda *_: self.reserved
        gate = {"slice_id": "b", "slice_state_path": str(self.state), "slice_state_sha256": "slice-sha",
                "path": "/run/failure.json", "sha256": "failure-sha"}
        self.workflow.history = lambda path, _: ([(4, self.state, {"status": "accepted", "author_agent_id": "original-author"})]
            if str(path).endswith("/slices/b") else [(5, Path("/run/repo/state-5.json"), {"slice_gate_reservation": gate})])
        dependency = {"path": "/run/repo/failed-check-checkpoints/repository-sha/b.json", "sha256": "checkpoint-sha"}
        historical = Mock(return_value={"dependency_checkpoint": dependency})
        self.workflow._load_internal = lambda name: {"autonomous_slice_checks": object(),
                                                     "slice_gate_failure": SimpleNamespace(verify_historical=historical)}[name]
        self.workflow.verify_failed_check_checkpoint = lambda *_: self.checkpoint
        self.assertEqual(dependency["path"], self.resolve()["path"])
        dependency["sha256"] = "foreign"
        with self.assertRaisesRegex(ValueError, "another dependency checkpoint"):
            self.resolve()

    def test_failed_check_helpers_are_not_loaded_under_inherited_binding(self):
        self.workflow.helper_contract_binding = real_workflow.helper_contract_binding
        self.workflow.pending_slice_failed_check = lambda *_: self.fail("unsupported helper was loaded")
        with real_workflow.state.controller_binding.read_scope("/run/contract.json", (("/private", ("file",)),)):
            self.assertEqual("checkpoint-sha", self.resolve()["sha256"])

    def test_only_the_same_checkpoint_can_contribute_gate_repair_source(self):
        rows = [(1, Path("/slice/state-1.json"), {"status": "edited-unverified", "action": "gate-fix",
                                                   "integration_path": "/run/checkpoint.json"})]
        self.assertTrue(recovery.dependency_gate_repaired(rows, "/run/checkpoint.json"))
        self.assertFalse(recovery.dependency_gate_repaired(rows, "/run/foreign.json"))
        rows[0][2]["action"] = "review-fix"
        self.assertTrue(recovery.dependency_gate_repaired(rows, "/run/checkpoint.json"))
        self.assertFalse(recovery.dependency_gate_repaired(rows, "/run/foreign.json"))

    def test_historical_failure_requires_the_checkpoint_and_its_original_source_seals(self):
        self.checkpoint.update(start_manifest="/run/start.json", start_manifest_sha256="source-sha")
        reference = {"path": "/run/checkpoint.json", "sha256": "checkpoint-sha"}
        seals = {reference["path"]: reference["sha256"], "/run/start.json": "source-sha"}
        verify = lambda: failure.verify_dependency_checkpoint("/run/contract.json", "repo", "b", self.state,
                                                              "slice-sha", reference, seals, workflow=self.workflow, value={})
        self.assertEqual(self.checkpoint, verify())
        seals["/run/start.json"] = "tampered"
        with self.assertRaisesRegex(ValueError, "differs from its predecessor"):
            verify()
        seals["/run/start.json"] = "source-sha"
        seals[reference["path"]] = "tampered"
        with self.assertRaisesRegex(ValueError, "not sealed"):
            verify()
        seals[reference["path"]] = reference["sha256"]
        self.checkpoint.pop("start_manifest")
        self.checkpoint.pop("start_manifest_sha256")
        with self.assertRaisesRegex(ValueError, "differs from its predecessor"):
            verify()
        reference["sha256"] = None
        seals.pop(reference["path"])
        with self.assertRaisesRegex(ValueError, "not sealed"):
            verify()

    def test_historical_failed_check_uses_its_own_verifier(self):
        self.checkpoint.update(kind="autonomous-slice-failed-check-checkpoint-v1",
                               start_manifest="/run/start.json", start_manifest_sha256="source-sha")
        reference = {"path": "/run/checkpoint.json", "sha256": "checkpoint-sha"}
        seals = {reference["path"]: reference["sha256"], "/run/start.json": "source-sha"}
        self.workflow.verify_failed_check_checkpoint = lambda *_: self.checkpoint
        verify = lambda: failure.verify_dependency_checkpoint("/run/contract.json", "repo", "b", self.state,
                                                              "slice-sha", reference, seals, workflow=self.workflow, value={})
        self.assertEqual(self.checkpoint, verify())
        self.workflow.read_policy = lambda *_: (("/private", ("file",)),)
        with self.assertRaisesRegex(ValueError, "unrestricted read policy"):
            verify()
        self.workflow.read_policy = lambda *_: ()
        self.workflow.helper_contract_binding = real_workflow.helper_contract_binding
        with real_workflow.state.controller_binding.read_scope("/run/contract.json", (("/private", ("file",)),)):
            with self.assertRaisesRegex(ValueError, "unrestricted read policy"):
                verify()


if __name__ == "__main__":
    unittest.main()
