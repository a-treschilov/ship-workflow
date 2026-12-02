"""Executable v2 lifecycle fixtures, without agents, Docker or product repositories."""

import copy
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture, SCRIPT, state, workflow

class LifecycleTests(LifecycleFixture, unittest.TestCase):
    def test_completion_audits_the_snapshot_it_certifies(self):
        self.ready()
        self.implement()
        self.verify()
        with patch.object(workflow, "validate_history", wraps=workflow.validate_history) as audit:
            workflow.complete(self.contract, str(self.run / "completion.json"))
        snapshot = audit.call_args.kwargs["_snapshot"]
        certificate = state.load(self.run / "completion.json")
        self.assertEqual("verified", snapshot[-1][2]["status"])
        state_path = certificate["repos"]["api"]["state_path"]
        self.assertEqual(snapshot[-1][3], certificate["artifact_hashes"][state_path])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_completion_rejects_symlinked_repo_state(self):
        self.ready()
        self.implement()
        self.verify()
        latest = workflow.history(self.run / "api")[-1][1]
        copied = self.root / "copied-state.json"
        copied.write_bytes(latest.read_bytes())
        latest.unlink()
        latest.symlink_to(copied)
        with self.assertRaises((ValueError, OSError)):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertFalse((self.run / "completion.json").exists())

    def test_completion_rejects_state_changed_during_audit(self):
        self.ready()
        self.implement()
        self.verify()
        latest = workflow.history(self.run / "api")[-1][1]
        original = workflow.validate_history

        def change_during_audit(*args, **kwargs):
            record = state.load(latest)
            record["status"] = "blocked"
            latest.write_text(json.dumps(record))
            return original(*args, **kwargs)

        with patch.object(workflow, "validate_history", side_effect=change_during_audit):
            with self.assertRaisesRegex(ValueError, "Completion state changed"):
                workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertFalse((self.run / "completion.json").exists())

    def test_extend_seals_enforces_read_exclusions(self):
        private = self.repo / "private"
        private.write_text("secret")
        value = {**self.c, "read_excludes": {"api": ["private"]}}
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.extend_seals(value, {}, [str(private)], None)

    def test_transition_rejects_symlinked_repo_history(self):
        directory = self.run / "api"
        directory.rename(self.run / "saved-api")
        outside = self.root / "external-repo-history"
        outside.mkdir()
        directory.symlink_to(outside, target_is_directory=True)
        request = self.save("transition-request.json", {"status": "initialized"})
        with self.assertRaises((ValueError, OSError)):
            workflow.transition(self.contract, "api", request, str(directory / "state-1.json"))
        self.assertEqual([], list(outside.iterdir()))

    def test_evidence_proof_rejects_manifest_swapped_into_excluded_path(self):
        protected = self.run / "private"
        protected.mkdir()
        evidence = self.evidence("fix.ac-1")
        record = state.load(evidence)
        manifest = Path(record["after_manifest"])
        secret = protected / "manifest.json"
        secret.write_bytes(manifest.read_bytes())
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        guard_path = workflow._artifact_access.guard_path
        swapped = False

        def swap_after_guard(path, policy, **kwargs):
            nonlocal swapped
            result = guard_path(path, policy, **kwargs)
            if Path(path) == manifest and not swapped:
                manifest.unlink()
                manifest.symlink_to(secret)
                swapped = True
            return result

        with patch.object(workflow._artifact_access, "guard_path", side_effect=swap_after_guard):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.proof(value, "api", evidence, state.load(self.initial), "fix.ac-1")
        self.assertTrue(swapped)

    def test_evidence_proof_rejects_excluded_file_swapped_after_validation(self):
        protected = self.run / "private"
        protected.mkdir()
        secret = protected / "evidence.json"
        secret.write_text('{}')
        evidence = self.run / "evidence.json"
        evidence.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        absolute_file = workflow._artifact_access.absolute_file

        def swap_after_validation(path, policy=None):
            result = absolute_file(path, policy)
            if Path(path) == evidence:
                evidence.unlink()
                evidence.symlink_to(secret)
            return result

        with patch.object(workflow._artifact_access, "absolute_file", side_effect=swap_after_validation):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.proof(value, "api", str(evidence), state.load(self.initial), "fix.ac-1")

    def test_accepted_slices_do_not_read_excluded_source(self):
        protected = self.repo / "private"
        protected.mkdir()
        (protected / "secret.txt").write_text("private")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        event = {"status": "accepted", "accepted_files": {"private/secret.txt": {"kind": "missing"}},
                 "dependency_states": {}}
        with patch.object(workflow, "history", return_value=[(1, self.run / "state-1.json", event)]):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.accepted_slices(self.contract, "api", {"a"})

    def test_repair_recovery_does_not_read_excluded_declarations(self):
        protected = self.run / "private"
        protected.mkdir()
        source = protected / "recovery.json"
        source.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        for operation, field in ((workflow.phase_binding_recovery, "phase_binding_recovery_path"),
                                 (workflow.author_identity_recovery, "author_identity_recovery_path")):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    operation(self.contract, value, "api", {field: str(source)}, [], {})

    def test_budget_grant_does_not_read_excluded_file(self):
        protected = self.run / "private"
        protected.mkdir()
        grant = protected / "grant.json"
        grant.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        events = [(1, self.run / "api/state-1.json", {"status": "needs-fix"})]
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.apply_budget_grant(self.contract, value, "api",
                                        {"status": "needs-fix", "budget_grant_path": str(grant)}, events, {}, {})

    def test_repair_capsule_does_not_read_excluded_file(self):
        protected = self.run / "private"
        protected.mkdir()
        capsule = protected / "capsule.json"
        capsule.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.check_repair_capsule(self.contract, value, "api", str(capsule), [], "author", "fingerprint")

    def test_phase_does_not_read_excluded_request(self):
        protected = self.repo / "private"
        protected.mkdir()
        request = protected / "phase.json"
        request.write_text('{}')
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.phase(self.contract, str(request), str(self.run / "telemetry/phase-start.json"))

    def test_slice_matrix_does_not_read_excluded_evidence(self):
        protected = self.repo / "private"
        protected.mkdir()
        evidence = protected / "evidence.json"
        evidence.write_text('{"status":"passed"}')
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        matrix = self.save("excluded-matrix.json", self.artifact(rows=[{
            "criterion_id": "fix.ac-1", "part": "part", "status": "unverified", "assertion": "checked",
            "reason": "pending review", "evidence_paths": [str(evidence)]
        }]))
        value = workflow.contract(self.contract)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.slice_matrix(value, "api", self.slice_item("a", ["source.txt"]), matrix,
                                  state.load(self.initial))

    def test_completion_rejects_symlinked_slice_history(self):
        self.ready()
        self.implement()
        self.verify()
        outside = self.root / "external-slice"
        outside.mkdir()
        slices = self.run / "api/slices"
        slices.mkdir()
        (slices / "foreign").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Slice history cannot be a symlink"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertFalse((self.run / "completion.json").exists())

    def test_completion_rejects_symlinked_slice_directory(self):
        self.ready()
        self.implement()
        self.verify()
        outside = self.root / "external-slices"
        outside.mkdir()
        (self.run / "api/slices").symlink_to(outside, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertFalse((self.run / "completion.json").exists())

    def test_completion_rejects_slice_directory_swapped_after_enumeration(self):
        self.ready()
        self.implement()
        self.verify()
        outside = self.root / "external-slice"
        outside.mkdir()
        (outside / "state-1.json").write_text('{}')
        directory = self.run / "api/slices/foreign"
        directory.mkdir(parents=True)
        guarded_history = workflow.guarded_history
        swapped = False

        def swap_before_read(path, value, *, pinned=False):
            nonlocal swapped
            if Path(path).name == "foreign":
                directory.rename(directory.with_name("moved"))
                directory.symlink_to(outside, target_is_directory=True)
                swapped = True
            return guarded_history(path, value, pinned=pinned)

        with patch.object(workflow, "guarded_history", side_effect=swap_before_read):
            with self.assertRaises((ValueError, OSError)):
                workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertTrue(swapped)
        self.assertFalse((self.run / "completion.json").exists())

    def test_requirement_amendment_rejects_excluded_file_swapped_after_validation(self):
        protected = self.run / "private"
        protected.mkdir()
        secret = protected / "amendment.json"
        secret.write_text('{}')
        amendment = self.run / "amendment.json"
        amendment.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        absolute_file = workflow.absolute_file

        def swap_after_validation(path, policy=None):
            result = absolute_file(path, policy)
            if Path(path) == amendment:
                amendment.unlink()
                amendment.symlink_to(secret)
            return result

        with patch.object(workflow, "absolute_file", side_effect=swap_after_validation):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.requirement_amendment(value, self.contract, str(amendment), str(self.run / "state.json"))

    def test_deferral_history_rejects_excluded_file_swapped_after_validation(self):
        protected = self.repo / "private"
        protected.mkdir()
        secret = protected / "decision.json"
        secret.write_text(json.dumps({"finding_id": "secret", "reason": "private", "review_round": 1}))
        decision = self.run / "decision.json"
        decision.write_text(json.dumps({"finding_id": "allowed", "reason": "ok", "review_round": 1}))
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        value = workflow.contract(self.contract)
        events = [(1, self.run / "api/state-1.json", {"deferral_applied": True,
                   "review_deferral_paths": [str(decision)]})]
        absolute_file = workflow.absolute_file

        def swap_after_validation(path, policy=None):
            result = absolute_file(path, policy)
            if Path(path) == decision:
                decision.unlink()
                decision.symlink_to(secret)
            return result

        with patch.object(workflow, "absolute_file", side_effect=swap_after_validation):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.deferral_history(events, value)

    def test_transition_does_not_read_excluded_request(self):
        protected = self.repo / "private"
        protected.mkdir()
        request = protected / "request.json"
        request.write_text('{}')
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        load = state.load

        def guarded_load(path, *args, **kwargs):
            self.assertNotEqual(request, Path(path), "Excluded transition request was read")
            return load(path, *args, **kwargs)

        with patch.object(state, "load", side_effect=guarded_load):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.transition(self.contract, "api", str(request), str(self.run / "api/state-1.json"))

    def test_replacement_freezes_bootstrap_read_policy(self):
        group = self.root / "plans/.fix-runs"
        old, new = group / "old", group / "new"
        old.mkdir(parents=True)
        (new / "inputs").mkdir(parents=True)
        for run in (old, new):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        prior = {**self.c, "run_id": "old", "budget_work_items": {"api": "work-1"}}
        old_contract = old / "contract.json"
        old_contract.write_text(json.dumps(prior))
        state.validate_run(str(old_contract), "first", workflow)
        draft = new / "inputs/replacement-contract.json"
        draft.write_text(json.dumps({**prior, "run_id": "new"}))
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("fixture")
        bootstrap = ((str(self.repo), ("private",)),)
        checked = workflow.replace_setup(str(old_contract), str(draft), "Correct scope", bootstrap_policy=bootstrap,
                                         check=True)
        self.assertEqual("ready", checked["status"])
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct scope", bootstrap_policy=(),
                                   expected_check=checked["check_sha256"])
        workflow.replace_setup(str(old_contract), str(draft), "Correct scope", bootstrap_policy=bootstrap,
                               expected_check=checked["check_sha256"])
        published = new / "contract.json"
        self.assertEqual(bootstrap, state.contract_read_policy(str(published)))
        value = workflow.contract(str(published))
        self.assertEqual(bootstrap, workflow.read_policy(value))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.guarded_load(private / "secret.txt", value)

    def test_replace_setup_preserves_files_and_binds_successor(self):
        plans = self.root / "plans"
        old_run = plans / ".fix-runs" / "old"
        new_run = plans / ".fix-runs" / "new"
        old_run.mkdir(parents=True)
        (new_run / "inputs").mkdir(parents=True)
        old = {**self.c, "run_id": "old", "budget_work_items": {"api": "work-1"}}
        new = {**old, "run_id": "new"}
        for run, contract in ((old_run, old), (new_run, new)):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        old_contract = old_run / "contract.json"
        old_contract.write_text(json.dumps(old))
        state.validate_run(str(old_contract), "first", workflow)
        original = {p: p.read_bytes() for p in old_run.rglob("*") if p.is_file()}
        draft = new_run / "inputs/replacement-contract.json"
        draft.write_text(json.dumps(new))
        missing_policy = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup",
                                         "--contract", str(old_contract), "--successor-draft", str(draft),
                                         "--reason", "Correct the approved scope"], capture_output=True, text=True)
        self.assertNotEqual(0, missing_policy.returncode)
        self.assertFalse((old_run / "setup-replacement.json").exists())
        draft.write_text(json.dumps({**new, "budget_work_items": {"api": "different"}}))
        with self.assertRaisesRegex(ValueError, "work item mismatch"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        self.assertFalse((old_run / "setup-replacement.json").exists())
        other_repo = self.root / "other-repository"
        other_repo.mkdir()
        draft.write_text(json.dumps({**new, "repo_paths": {"api": str(other_repo)}}))
        with self.assertRaisesRegex(ValueError, "repository mismatch"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        self.assertFalse((old_run / "setup-replacement.json").exists())
        draft.write_text(json.dumps(new))
        before_check = {p: p.read_bytes() for run in (old_run, new_run)
                        for p in run.rglob("*") if p.is_file()}
        checked = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                         bootstrap_policy=(), check=True)
        self.assertEqual("ready", checked["status"])
        original_metadata = (old_run / "run.json").read_bytes()
        validate_stores = workflow.validate_store_roots
        def change_setup_during_check(value):
            validate_stores(value)
            (old_run / "run.json").write_bytes(original_metadata + b" ")
        with patch.object(workflow, "validate_store_roots", side_effect=change_setup_during_check):
            with self.assertRaisesRegex(ValueError, "Original setup changed during replacement check"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                       bootstrap_policy=())
        (old_run / "run.json").write_bytes(original_metadata)
        original_draft = draft.read_bytes()
        def change_draft_during_check(value):
            validate_stores(value)
            draft.write_bytes(original_draft + b" ")
        with patch.object(workflow, "validate_store_roots", side_effect=change_draft_during_check):
            with self.assertRaisesRegex(ValueError, "Successor setup changed during replacement check"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                       bootstrap_policy=(), expected_check=checked["check_sha256"])
        draft.write_bytes(original_draft)
        self.assertFalse((old_run / "setup-replacement.json").exists())
        self.assertEqual(before_check, {p: p.read_bytes() for run in (old_run, new_run)
                                        for p in run.rglob("*") if p.is_file()})
        policy = self.root / "read-policy.json"
        policy.write_text("{}")
        with self.assertRaisesRegex(ValueError, "read policy changed while acquiring locks"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                   bootstrap_policy=(), policy_path=policy, policy_sha256="0" * 64)
        self.assertFalse((old_run / "setup-replacement.json").exists())
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--check",
                                 "--contract", str(old_contract), "--successor-draft", str(draft),
                                 "--reason", "Correct the approved scope", "--read-policy", str(policy),
                                 "--bootstrap-read-policy", "{}"],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ready", json.loads(result.stdout)["status"])
        old_work = old_run / "state-1.json"
        new_work = new_run / "state-1.json"
        old_work.write_text("{}")
        new_work.write_text("{}")
        draft.write_text(json.dumps({**new, "slice_schedules": []}))
        blocked = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                         bootstrap_policy=(), check=True)
        self.assertEqual("blocked", blocked["status"])
        self.assertTrue({"original_setup", "successor_setup", "slice_schedules"} <=
                        {item.get("check") for item in blocked["blockers"]})
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--check",
                                 "--contract", str(old_contract), "--successor-draft", str(draft),
                                 "--reason", "Correct the approved scope", "--read-policy", "{}"],
                                capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual({"original_setup", "successor_setup", "slice_schedules"},
                         {item.get("check") for item in json.loads(result.stdout)["blockers"]})
        old_work.unlink()
        new_work.unlink()
        draft.write_text(json.dumps(new))
        private = self.repo / "private"
        private.mkdir()
        forbidden_policy = private / "policy.json"
        forbidden_policy.write_text("not JSON")
        bootstrap = json.dumps({"repo_paths": {"api": str(self.repo)}, "read_excludes": {"api": ["private"]}})
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--check",
                                 "--contract", str(old_contract), "--successor-draft", str(draft),
                                 "--reason", "Correct the approved scope", "--read-policy", str(forbidden_policy),
                                 "--bootstrap-read-policy", bootstrap], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("read_excludes", result.stderr)
        forbidden_policy.unlink()
        private.rmdir()
        draft.write_text(json.dumps({**new, "slice_schedules": []}))
        with patch.object(workflow, "budget_continuity", side_effect=ValueError("broken predecessor history")):
            diagnostic = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                                bootstrap_policy=(), check=True)
        self.assertEqual("blocked", diagnostic["status"])
        self.assertTrue({"predecessor_discovery", "slice_schedules"} <=
                        {item.get("check") for item in diagnostic["blockers"]})
        draft.write_text(json.dumps(new))
        excluded = plans / ".fix-runs" / "unreadable"
        excluded.mkdir()
        (excluded / "contract.json").write_text("{")
        guarded_names = workflow.guarded_names
        def refuse_excluded(directory, value, **kwargs):
            self.assertNotEqual(excluded, Path(directory))
            return guarded_names(directory, value, **kwargs)
        with patch.object(workflow, "guarded_names", side_effect=refuse_excluded):
            skipped = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                             bootstrap_policy=(), check=True,
                                             excluded_related_runs=["unreadable"])
        self.assertEqual("blocked", skipped["status"])
        self.assertTrue(any(item.get("check") == "related_runs" for item in skipped["blockers"]))
        policy = ((str(plans / ".fix-runs"), ("unreadable",)),)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            state.guard_excluded_paths(excluded / "contract.json", policy, pinned=True)
        draft.write_text(json.dumps({**new, "budget_continuity": [{"repo": "api",
                         "source_contract_path": str(excluded / "contract.json") }]}))
        with patch.object(workflow, "guarded_load", wraps=workflow.guarded_load) as loads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                       bootstrap_policy=(), check=True,
                                       excluded_related_runs=["unreadable"])
        self.assertNotIn(excluded / "contract.json", [Path(call.args[0]) for call in loads.call_args_list])
        draft.write_text(json.dumps(new))
        with self.assertRaisesRegex(ValueError, "requires check mode"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                   bootstrap_policy=(), excluded_related_runs=["unreadable"])
        (excluded / "contract.json").unlink()
        excluded.rmdir()
        unrelated = plans / ".fix-runs" / "unrelated"
        unrelated.mkdir()
        unrelated_contract = unrelated / "contract.json"
        unrelated_contract.write_text(json.dumps({**new, "run_id": "unrelated",
                                                   "budget_work_items": {"api": "other"}}))
        observed = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                          bootstrap_policy=(), check=True)
        self.assertEqual("ready", observed["status"])
        unrelated_contract.write_text(unrelated_contract.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                   bootstrap_policy=(), expected_check=observed["check_sha256"])
        unrelated_contract.unlink()
        unrelated.rmdir()
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(str(old_contract), str(draft), "A different reason", bootstrap_policy=(),
                                   expected_check=checked["check_sha256"])
        self.assertFalse((old_run / "setup-replacement.json").exists())
        unexpected_contract = new_run / "contract.json"
        unexpected_contract.write_text(json.dumps(new))
        checked = workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope",
                                         bootstrap_policy=(), check=True)
        self.assertEqual("blocked", checked["status"])
        self.assertTrue(any(item.get("check") == "publication" for item in checked["blockers"]))
        unexpected_contract.unlink()
        publish = workflow.publish_once
        def interrupt_temporary(path, payload, value, **kwargs):
            if path == old_run / "setup-replacement.json":
                kwargs["temporary_path"].write_bytes(b"partial")
                raise OSError("interrupted temporary write")
            publish(path, payload, value, **kwargs)
        with patch.object(workflow, "publish_once", side_effect=interrupt_temporary):
            with self.assertRaisesRegex(OSError, "interrupted temporary write"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        def interrupt_publication(path, payload, value, **kwargs):
            if path == new_run / "contract.json":
                raise OSError("interrupted")
            publish(path, payload, value, **kwargs)
        with patch.object(workflow, "publish_once", side_effect=interrupt_publication):
            with self.assertRaisesRegex(OSError, "interrupted"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the approved scope", bootstrap_policy=())
        self.assertTrue((old_run / "setup-replacement.json").is_file())
        self.assertFalse((new_run / "contract.json").exists())
        with self.assertRaisesRegex(ValueError, "Conflicting replacement"):
            workflow.replace_setup(str(old_contract), str(draft), "Different reason", bootstrap_policy=())
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "replace-setup", "--contract", str(old_contract),
                                 "--successor-draft", str(draft), "--reason", "Correct the approved scope", "--read-policy", "{}"],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        new_contract = new_run / "contract.json"
        result = workflow.contract(new_contract)
        self.assertEqual("old", result["_setup_replacements"][0]["run_id"])
        state.validate_run(str(new_contract), "replacement", workflow)
        digest = workflow.digest(str(new_contract), "api")
        self.assertEqual("old", digest["setup_replacements"][0]["run_id"])
        self.assertEqual("uninitialized", digest["current_status"])
        self.assertEqual("replaced", workflow.digest(str(old_contract), "api")["current_status"])
        self.assertEqual(original, {p: p.read_bytes() for p in original})
        closure = old_run / "setup-replacement.json"
        closure_bytes = closure.read_bytes()
        closure.write_bytes(closure_bytes + b" ")
        with self.assertRaisesRegex(ValueError, "closure mismatch"):
            workflow.contract(new_contract)
        closure.write_bytes(closure_bytes)
        setup_end = old_run / "telemetry/setup-first-end.json"
        original_end = setup_end.read_bytes()
        setup_end.write_bytes(original_end + b" ")
        with self.assertRaisesRegex(ValueError, "setup artifacts changed"):
            workflow.contract(new_contract)
        setup_end.write_bytes(original_end)
        third_run = plans / ".fix-runs/third"
        (third_run / "inputs").mkdir(parents=True)
        (third_run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": "third",
                                                         "workflow": "fix", "repos": ["api"]}))
        third_draft = third_run / "inputs/replacement-contract.json"
        third_draft.write_text(json.dumps({**new, "run_id": "third"}))
        workflow.replace_setup(str(new_contract), str(third_draft), "Correct it again", bootstrap_policy=())
        third = workflow.contract(third_run / "contract.json")
        self.assertEqual(["new", "old"], [item["run_id"] for item in third["_setup_replacements"]])
        with self.assertRaisesRegex(ValueError, "replacement cycle"):
            workflow.replacement_chain({**new, "setup_replacement": {
                "contract_path": str(new_contract), "contract_sha256": "f" * 64, "reason": "cycle", "files": {}}},
                new_contract)
        with self.assertRaisesRegex(ValueError, "has been replaced"):
            workflow.contract(old_contract)
        with self.assertRaisesRegex(ValueError, "has been replaced"):
            workflow.mark_work_started(old_contract)
        self.assertFalse((old_run / "activity-started.json").exists())
        validation = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-run", "--contract",
                                     str(old_contract), "--attempt-id", "after-closure"],
                                    capture_output=True, text=True)
        self.assertNotEqual(0, validation.returncode)
        self.assertFalse((old_run / "telemetry/setup-after-closure-start.json").exists())
        captured = old_run / "late-capture.json"
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "capture", "--repo", str(self.repo),
                                 "--scope", self.scope, "--out", str(captured)], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(captured.exists())
        alias = self.root / "run-alias"
        alias.symlink_to(old_run, target_is_directory=True)
        aliased_output = alias / "aliased-capture.json"
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "capture", "--repo", str(self.repo),
                                 "--scope", self.scope, "--out", str(aliased_output)], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertFalse(aliased_output.exists())
        contract_alias = self.root / "alias-contract.json"
        contract_alias.symlink_to(old_contract)
        with self.assertRaisesRegex(ValueError, "has been replaced"):
            workflow.mark_work_started(contract_alias, "api")
        validation = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-run", "--contract",
                                     str(contract_alias), "--attempt-id", "aliased"], capture_output=True, text=True)
        self.assertNotEqual(0, validation.returncode)
        self.assertFalse((old_run / "telemetry/setup-aliased-start.json").exists())
        old_contract.write_bytes(old_contract.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            workflow.contract(third_run / "contract.json")

    def test_setup_history_rejects_work_and_changed_contract(self):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": "run-1", "workflow": "fix", "repos": ["api"]})
        state.validate_run(self.contract, "first", workflow)
        self.assertTrue(workflow.setup_history(self.contract, self.c))
        restricted = {**self.c, "read_excludes": {"api": ["private"]}}
        self.assertTrue(workflow.setup_history(self.contract, restricted))
        for name in ("api/state-1.json", "api/slices/s1/state-1.json", "activity-started.json",
                     "budget-grants/grant.json", "reviews/round.json"):
            forbidden = self.run / name
            forbidden.parent.mkdir(parents=True, exist_ok=True)
            forbidden.write_text("{}")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "lifecycle or work"):
                workflow.setup_history(self.contract, self.c)
            forbidden.unlink()
            if forbidden.parent.name in {"budget-grants", "reviews"}:
                forbidden.parent.rmdir()
        event = self.run / "telemetry/review-start.json"
        event.write_text(json.dumps({"schema_version": 2, "run_id": "run-1", "workflow": "fix",
                                     "phase": "review", "event": "phase-start"}))
        with self.assertRaisesRegex(ValueError, "Non-setup telemetry"):
            workflow.setup_history(self.contract, self.c)
        event.unlink()
        historic = self.run / "historical-state.json"
        historic.write_text(json.dumps({"schema_version": 2, "run_id": "run-1", "repo": "api",
                                        "status": "initialized"}))
        with self.assertRaisesRegex(ValueError, "work event"):
            workflow.setup_history(self.contract, self.c)
        historic.unlink()
        Path(self.contract).write_text(json.dumps(self.c) + " ")
        with self.assertRaisesRegex(ValueError, "Setup contract seal mismatch"):
            workflow.setup_history(self.contract, self.c)

    def test_setup_history_refuses_excluded_run_before_walking(self):
        run = self.repo / "private/run"
        run.mkdir(parents=True)
        contract = run / "contract.json"
        contract.write_text("{}")
        value = {"repo_paths": {"api": str(self.repo)}, "read_excludes": {"api": ["private"]}}
        with patch.object(os, "walk", side_effect=AssertionError("excluded run was listed")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.setup_history(contract, value)

    def test_setup_history_never_walks_swapped_excluded_directory(self):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": "run-1", "workflow": "fix", "repos": ["api"]})
        state.validate_run(self.contract, "first", workflow)
        private = self.repo / "private"
        private.mkdir()
        (private / "protected.txt").write_text("secret")
        allowed = self.run / "safe"
        allowed.mkdir()
        (allowed / "input.txt").write_text("allowed")
        original_open = os.open
        swapped = False

        def swap(name, flags, *args, **kwargs):
            nonlocal swapped
            if name == "safe" and kwargs.get("dir_fd") is not None and not swapped:
                swapped = True
                allowed.rename(self.run / "moved")
                allowed.symlink_to(private, target_is_directory=True)
            return original_open(name, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=swap):
            with self.assertRaises((ValueError, OSError)):
                workflow.setup_history(self.contract, self.c)
        self.assertTrue(swapped)

    def test_failed_setup_can_be_replaced_without_rewriting_telemetry(self):
        plans = self.root / "plans/.fix-runs"
        old_run, new_run = plans / "bad", plans / "good"
        old_run.mkdir(parents=True)
        (new_run / "inputs").mkdir(parents=True)
        old = {**self.c, "run_id": "bad", "budget_work_items": {"api": "work-1"}, "criteria": [],
               "read_excludes": {"api": ["private"]}}
        new = {**self.c, "run_id": "good", "budget_work_items": {"api": "work-1"},
               "read_excludes": {"api": ["private"]}}
        for run in (old_run, new_run):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        old_contract = old_run / "contract.json"
        old_contract.write_text(json.dumps(old))
        with self.assertRaises(ValueError):
            state.validate_run(str(old_contract), "first", workflow)
        originals = {p: p.read_bytes() for p in old_run.rglob("*") if p.is_file()}
        draft = new_run / "inputs/replacement-contract.json"
        draft.write_text(json.dumps(new))
        with self.assertRaisesRegex(ValueError, "Bootstrap read policy omits"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct invalid criteria", bootstrap_policy=())
        workflow.replace_setup(str(old_contract), str(draft), "Correct invalid criteria",
                               bootstrap_policy=((str(self.repo), ("private",)),))
        state.validate_run(str(new_run / "contract.json"), "new", workflow)
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})

    def test_failed_setup_preserves_malformed_declared_slice_schedule(self):
        group = self.root / "plans/.fix-runs"
        old, new = group / "old", group / "new"
        old.mkdir(parents=True)
        (new / "inputs").mkdir(parents=True)
        for run in (old, new):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        schedule = old / "slices-approved.json"
        schedule.write_text("{")
        base = {**self.c, "budget_work_items": {"api": "work-1"}}
        old_contract = old / "contract.json"
        old_contract.write_text(json.dumps({**base, "run_id": "old", "slice_schedules": {
            "api": {"path": str(schedule), "sha256": workflow.sha(schedule)}}}))
        with self.assertRaises(json.JSONDecodeError):
            state.validate_run(str(old_contract), "first", workflow)
        draft = new / "inputs/replacement-contract.json"
        draft.write_text(json.dumps({**base, "run_id": "new"}))
        workflow.replace_setup(str(old_contract), str(draft), "Correct slice schedule", bootstrap_policy=())
        self.assertEqual(b"{", schedule.read_bytes())
        workflow.contract(new / "contract.json")

    def test_concurrent_replacements_have_one_winner(self):
        group = self.root / "plans/.fix-runs"
        old = group / "old"
        old.mkdir(parents=True)
        metadata = {"schema_version": 2, "workflow": "fix", "repos": ["api"]}
        (old / "run.json").write_text(json.dumps({**metadata, "run_id": "old"}))
        old_contract = old / "contract.json"
        original = {**self.c, "run_id": "old", "budget_work_items": {"api": "work-1"}}
        old_contract.write_text(json.dumps(original))
        state.validate_run(str(old_contract), "first", workflow)
        processes = []
        for identifier in ("one", "two"):
            run = group / identifier
            (run / "inputs").mkdir(parents=True)
            (run / "run.json").write_text(json.dumps({**metadata, "run_id": identifier}))
            draft = run / "inputs/replacement-contract.json"
            draft.write_text(json.dumps({**original, "run_id": identifier}))
            processes.append(subprocess.Popen(["python3", "-I", "-B", str(SCRIPT), "replace-setup",
                                              "--contract", str(old_contract), "--successor-draft", str(draft),
                                              "--reason", "Correct scope", "--read-policy", "{}"], stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE, text=True))
        results = [process.communicate(timeout=30) for process in processes]
        self.assertEqual([0, 1], sorted(process.returncode for process in processes), results)
        winners = [group / name / "contract.json" for name in ("one", "two") if (group / name / "contract.json").exists()]
        self.assertEqual(1, len(winners))
        workflow.contract(winners[0])

    def test_predecessor_repair_telemetry_requires_charged_state(self):
        group = self.root / "plans/.fix-runs"
        self.new_budget_run("actual", run_group=group)
        self.ready()
        source = self.contract
        start = self.run / "telemetry/repair-start.json"
        end = self.run / "telemetry/repair-end.json"
        workflow.phase_from_flags(source, str(start), phase_id="repair", phase="review-fix", event="phase-start",
                                  repo="api", at="2025-01-01T00:00:00Z")
        self.new_budget_run("new", predecessor=source, run_group=group)
        self.c["budget_work_items"] = {"api": "work-1"}
        with self.assertRaisesRegex(ValueError, "open work phase"):
            workflow.reserve_predecessors(self.c, Path(self.contract), "a" * 64, self.c)
        second_start = Path(source).parent / "telemetry/other-start.json"
        workflow.phase_from_flags(source, str(second_start), phase_id="other", phase="review-fix",
                                  event="phase-start", repo="api", at="2025-01-01T00:00:00Z")
        malformed = Path(source).parent / "telemetry/bad-start.json"
        malformed.write_text("{")
        diagnostics = []
        workflow.reserve_predecessors(self.c, Path(self.contract), "a" * 64, self.c,
                                      diagnostics=diagnostics)
        self.assertEqual({"repair", "other", "bad"}, {item["phase_id"] for item in diagnostics})
        self.assertIn("start.repair_source", next(item for item in diagnostics
                                                  if item["phase_id"] == "repair")["missing_bindings"])
        malformed.unlink()
        second_start.unlink()
        workflow.phase_from_flags(source, str(end), phase_id="repair", phase="review-fix", event="phase-end",
                                  repo="api", status="passed", at="2025-01-01T00:01:00Z")
        with self.assertRaisesRegex(ValueError, "repair phase repair is missing"):
            workflow.reserve_predecessors(self.c, Path(self.contract), "a" * 64, self.c)
        self.assertFalse((Path(source).parent / "api/successor-reservation.json").exists())

    def test_replace_setup_after_failed_and_blocked_gate_repairs(self):
        self.replacement_after_gate_repairs()

    def test_replace_setup_refuses_second_unrecorded_successful_repair(self):
        self.replacement_after_gate_repairs(extra_success=True)

    def test_replace_setup_recovers_legacy_repair_with_approved_observations(self):
        self.legacy_replacement()

    def test_replace_setup_refuses_reverted_write_outside_legacy_scope(self):
        self.legacy_replacement(outside_scope=True)

    def test_replace_setup_refuses_legacy_failed_launch_overlapping_work(self):
        self.legacy_replacement(overlap=True)

    def test_replace_setup_refuses_unapproved_legacy_author(self):
        self.legacy_replacement(unauthorized=True)

    def test_replace_setup_refuses_gaps_in_signed_legacy_observation(self):
        self.legacy_replacement(coverage_gap=True)

    def test_replace_setup_refuses_writer_after_legacy_submission(self):
        self.legacy_replacement(settlement_writer=True)



    def test_generic_capture_refuses_reserved_legacy_run(self):
        reservation = self.run / "api/successor-reservation.json"
        reservation.write_text("{}")
        output = self.run / "unexpected.json"
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "capture", "--repo", str(self.repo),
                                 "--scope", self.scope, "--out", str(output)], capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("reserved for a successor", result.stderr)
        self.assertFalse(output.exists())

    def test_replacement_applies_bootstrap_exclusions_before_reading_contracts(self):
        group = self.root / "plans/.fix-runs"
        old, new = group / "old", group / "new"
        old.mkdir(parents=True)
        (new / "inputs").mkdir(parents=True)
        contract = old / "contract.json"
        draft = new / "inputs/replacement-contract.json"
        contract.write_text("{}")
        draft.write_text("{}")
        for protected in (contract, draft):
            relative = protected.relative_to(self.root).as_posix()
            with self.subTest(protected=protected):
                with patch.object(workflow.state, "load", side_effect=AssertionError("excluded file was read")):
                    with self.assertRaisesRegex(ValueError, "read_excludes"):
                        workflow.replace_setup(str(contract), str(draft), "correct scope",
                                               bootstrap_policy=((str(self.root), (relative,)),))

    def test_replace_setup_keeps_predecessor_gate_budget(self):
        group = self.root / "plans/.fix-runs"
        self.new_budget_run("actual", run_group=group)
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        self.source.write_text("review repair\n")
        proof = self.evidence("fix.ac-1")
        proof_record = state.load(proof)
        proof_record["claims"] = [{"id": "api-1", "assertion": "observable fix verified"}]
        self.save(Path(proof).name, proof_record)
        applied = self.save("round-1-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "observable result checked", "verification_kind": "empirical",
            "evidence_paths": [proof]}], failed=[], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        disposition = [{"id": "api-1", "status": "resolved", "reason": "fix checked", "evidence_paths": [proof]}]
        self.move("reviewed", review_path=self.review(dispositions=disposition))
        failed = self.evidence("gate.tests", status="failed")
        legacy_start = self.run / "telemetry/legacy-gate-start.json"
        legacy_end = self.run / "telemetry/legacy-gate-end.json"
        legacy = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repo": None,
                  "phase_id": "legacy-gate", "phase": "gate-fix", "event": "phase-start", "session_id": "",
                  "at": datetime.now(timezone.utc).isoformat()}
        state.write_once(legacy_start, legacy)
        self.source.write_text("gate repair\n")
        state.write_once(legacy_end, {**legacy, "event": "phase-end", "status": "passed",
                                     "at": datetime.now(timezone.utc).isoformat(),
                                     "start_sha256": workflow.sha(legacy_start)})
        self.move("edited-unverified", action="gate-fix", gate_failure_path=failed)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        actual = self.contract
        audit = workflow.validate_history(actual, "api")
        self.assertEqual(1, audit["gate_fix_budget"]["current_used_attempts"])
        phase_start = self.run / "telemetry/legacy-review-start.json"
        phase_end = self.run / "telemetry/legacy-review-end.json"
        workflow.phase_from_flags(actual, str(phase_start), phase_id="legacy-review", phase="review", event="phase-start",
                                  repo="api", at="2025-01-01T00:00:00Z")
        workflow.phase_from_flags(actual, str(phase_end), phase_id="legacy-review", phase="review", event="phase-end",
                                  repo="api", status="passed", at="2025-01-01T00:01:00Z")
        self.new_budget_run("setup", predecessor=actual, run_group=group)
        self.c["budget_work_items"] = {"api": "work-1"}
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": "setup", "workflow": "fix", "repos": ["api"]})
        setup = self.contract
        state.validate_run(setup, "setup", workflow)
        self.new_budget_run("replacement", predecessor=actual, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 1
        self.save("run.json", {"schema_version": 2, "run_id": "replacement", "workflow": "fix", "repos": ["api"]})
        self.c["telemetry_policy"] = {"repair_phase_required": True, "run_local_seals": True}
        draft = self.save("inputs/replacement-contract.json", self.c)
        Path(self.contract).unlink()
        missing = copy.deepcopy(self.c)
        missing.pop("budget_continuity")
        missing.pop("successor_scopes")
        Path(draft).write_text(json.dumps(missing))
        with self.assertRaisesRegex(ValueError, "predecessor is missing"):
            workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        Path(draft).write_text(json.dumps(self.c))
        with self.assertRaisesRegex(ValueError, "cannot reduce carried budget"):
            workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        self.c["budget_continuity"][0]["used_passes"] = 2
        Path(draft).write_text(json.dumps(self.c))
        duplicate_start = Path(actual).parent / "telemetry/legacy-gate-duplicate-start.json"
        duplicate_end = Path(actual).parent / "telemetry/legacy-gate-duplicate-end.json"
        state.write_once(duplicate_start, {**state.load(legacy_start), "phase_id": "legacy-gate-duplicate"})
        state.write_once(duplicate_end, {**state.load(legacy_end), "phase_id": "legacy-gate-duplicate",
                                        "start_sha256": workflow.sha(duplicate_start)})
        with self.assertRaisesRegex(ValueError, "Multiple repair phases claim the same lifecycle state"):
            workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        duplicate_start.unlink()
        duplicate_end.unlink()
        workflow.replace_setup(setup, draft, "Correct extraction", bootstrap_policy=())
        reservation = Path(actual).parent / "api/successor-reservation.json"
        self.assertTrue(reservation.is_file())
        with self.assertRaisesRegex(ValueError, "reserved for a successor"):
            workflow.mark_work_started(actual, "api")
        reserved_bytes = reservation.read_bytes()
        reservation.unlink()
        with self.assertRaisesRegex(ValueError, "reservation is missing"):
            workflow.contract(self.contract)
        reservation.write_bytes(reserved_bytes)
        end_before = phase_end.read_bytes()
        phase_end.write_bytes(end_before + b" ")
        with self.assertRaisesRegex(ValueError, "already reserved|reservation mismatch"):
            workflow.contract(self.contract)
        phase_end.write_bytes(end_before)
        value = workflow.contract(self.contract)
        lineage = workflow.GateFixLineage(value, "api")
        workflow.budget_continuity(value, "api", self.contract, gate_lineage=lineage)
        self.assertEqual(1, lineage.summary(0)["historical_used_attempts"])
        self.assertEqual(audit["history_sha256"], self.c["budget_continuity"][0]["source_history_sha256"])
        self.ready()
        setup_closure = Path(setup).parent / "setup-replacement.json"
        closure_before = setup_closure.read_bytes()
        setup_closure.write_bytes(closure_before + b" ")
        with self.assertRaisesRegex(ValueError, "closure mismatch"):
            workflow.validate_history(self.contract, "api")
        setup_closure.write_bytes(closure_before)
        self.implement()
        self.verify()
        completion = self.run / "completion.json"
        workflow.complete(self.contract, str(completion))
        certificate = state.load(completion)
        self.assertEqual("setup", certificate["setup_replacements"][0]["run_id"])
        self.assertEqual(1, certificate["repos"]["api"]["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual(2, certificate["repos"]["api"]["review_budget"]["historical_used_passes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        replacement = self.contract
        self.new_budget_run("later", predecessor=replacement, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("contract.json", self.c)
        summary = workflow.digest(self.contract, "api")
        self.assertEqual("ok", summary["status"], summary.get("errors"))
        self.assertEqual("setup", summary["setup_replacements"][0]["run_id"])
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))
        later = state.load(self.run / "completion.json")
        self.assertEqual("setup", later["setup_replacements"][0]["run_id"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        completion_path = self.run / "completion.json"
        original_certificate = completion_path.read_bytes()
        altered = dict(later)
        altered.pop("setup_replacements")
        completion_path.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "Completion replacement chain mismatch"):
            workflow.validate_history(self.contract, "api")
        completion_path.write_bytes(original_certificate)
        later_contract = self.contract
        self.new_budget_run("setup-again", predecessor=later_contract, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": "setup-again", "workflow": "fix", "repos": ["api"]})
        setup_again = self.contract
        state.validate_run(setup_again, "first", workflow)
        self.new_budget_run("replacement-again", predecessor=later_contract, run_group=group)
        self.c["budget_continuity"][0]["used_passes"] = 2
        self.save("run.json", {"schema_version": 2, "run_id": "replacement-again", "workflow": "fix", "repos": ["api"]})
        draft_again = self.save("inputs/replacement-contract.json", self.c)
        Path(self.contract).unlink()
        workflow.replace_setup(setup_again, draft_again, "Correct scope again", bootstrap_policy=())
        value = workflow.contract(self.contract)
        self.assertEqual("setup-again", value["_setup_replacements"][0]["run_id"])
        state.validate_run(self.contract, "first", workflow)
        third_run = group / "replacement-third"
        (third_run / "inputs").mkdir(parents=True)
        (third_run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": "replacement-third",
                                                         "workflow": "fix", "repos": ["api"]}))
        third_draft = third_run / "inputs/replacement-contract.json"
        third_draft.write_text(json.dumps({**self.c, "run_id": "replacement-third"}))
        workflow.replace_setup(self.contract, str(third_draft), "Correct scope once more", bootstrap_policy=())
        third = workflow.contract(third_run / "contract.json")
        self.assertEqual(["replacement-again", "setup-again"],
                         [entry["run_id"] for entry in third["_setup_replacements"]])

    def test_ship_contract_with_exclusions_and_deliverables_keeps_contract_path(self):
        plan = self.root / 'plan.md'
        plan.write_text('approved requirement')
        snapshot = self.run / 'approved-plan.md'
        snapshot.write_bytes(plan.read_bytes())
        self.c.update(workflow='ship', plan_path=str(plan), approved_snapshot=str(snapshot),
                      plan_sha256=workflow.sha(plan), read_excludes={'api': ['private']},
                      deliverables={'api': [{'id': 'document', 'path': str(self.root / 'output.md'),
                                             'criterion_ids': ['fix.ac-1']}]})
        self.save('contract.json', self.c)
        self.assertEqual('ship', workflow.contract(self.contract)['workflow'])

    def test_setup_validation_records_failure_then_pass_without_rewriting(self):
        self.save('run.json', {'schema_version': 2, 'run_id': 'run-1', 'workflow': 'fix', 'repos': ['api']})
        broken = copy.deepcopy(self.c)
        broken['criteria'] = []
        self.save('contract.json', broken)
        with self.assertRaisesRegex(ValueError, 'criteria cannot be empty'):
            state.validate_run(self.contract, 'one', workflow)
        start = self.run / 'telemetry/setup-one-start.json'
        end = self.run / 'telemetry/setup-one-end.json'
        first = start.read_bytes(), end.read_bytes()
        self.assertEqual('failed', state.load(end)['status'])
        self.assertEqual(workflow.sha(start), state.load(end)['start_sha256'])
        self.save('contract.json', self.c)
        with self.assertRaises((FileExistsError, ValueError)):
            state.validate_run(self.contract, 'one', workflow)
        self.assertEqual(first, (start.read_bytes(), end.read_bytes()))
        self.assertEqual('passed', state.validate_run(self.contract, 'two', workflow)['status'])

    def test_recovery_reconciles_independent_histories_and_seals_decision(self):
        sources, audits = [], {}
        for number, used in enumerate((2, 1, 1), 1):
            run = self.root / f"old-{number}"
            run.mkdir()
            contract = run / "contract.json"
            contract.write_text(json.dumps({"run_id": run.name, "repos": ["api"],
                                            "repo_paths": {"api": str(self.repo)}}))
            history = run / "state.json"
            history.write_text("{}")
            source = {"run_id": run.name, "contract_path": str(contract),
                      "contract_sha256": workflow.sha(contract), "state_path": str(history),
                      "state_sha256": workflow.sha(history), "used_passes": used}
            sources.append(source)
            audits[str(contract)] = {"run_id": run.name, "state_path": str(history),
                                     "state_sha256": workflow.sha(history), "review_fix_count": used,
                                     "grants": [], "granted_additional_passes": 0}
        item = {"repo": "api", "work_item": "work-1", "approved_by": "user",
                "user_authorization": "4 used and +2", "approval_question": "Approve 4 and +2?",
                "approved_at": "2026-01-01T00:00:00Z", "reason": "Reconcile histories",
                "additional_passes": 2, "used_passes": 4, "effective_limit": 5,
                "recovery_sources": sources}
        decision = self.save("recovery.json", item)
        item.update({"decision_path": decision, "decision_sha256": workflow.sha(decision)})
        self.c["budget_continuity"] = [item]
        with patch.object(workflow, "validate_history", side_effect=lambda path, repo, **kw: audits[str(path)]):
            self.assertEqual(1, workflow.review_budget([], self.contract, self.c, "api")[0])
            item["recovery_sources"] = [sources[0], sources[0]]
            Path(decision).write_text(json.dumps({k: v for k, v in item.items()
                                                  if k not in {"decision_path", "decision_sha256"}}))
            item["decision_sha256"] = workflow.sha(decision)
            with self.assertRaisesRegex(ValueError, "Duplicate or cyclic"):
                workflow.review_budget([], self.contract, self.c, "api")
            item["recovery_sources"] = sources
            Path(decision).write_text(json.dumps({k: v for k, v in item.items()
                                                  if k not in {"decision_path", "decision_sha256"}}))
            item["decision_sha256"] = workflow.sha(decision)
            item["used_passes"] = 3
            with self.assertRaisesRegex(ValueError, "decision does not match"):
                workflow.review_budget([], self.contract, self.c, "api")
            item["used_passes"] = 4
            Path(sources[0]["contract_path"]).write_text("{}")
            with self.assertRaisesRegex(ValueError, "contract seal mismatch"):
                workflow.review_budget([], self.contract, self.c, "api")

    def test_identified_related_run_requires_continuity(self):
        plans = self.root / "plans"
        current = plans / ".fix-runs" / "current" / "contract.json"
        current.parent.mkdir(parents=True)
        other = plans / ".ship-runs" / "earlier" / "contract.json"
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"budget_work_items": {"api": "work-1"},
                                     "repo_paths": {"api": str(self.repo)}}))
        value = {"budget_work_items": {"api": "work-1"}, "repo_paths": {"api": str(self.repo)}}
        with self.assertRaisesRegex(ValueError, "missing from budget continuity"):
            workflow.check_related_budgets(value, "api", current)
        other.write_text(json.dumps({"budget_work_items": {"api": "other"},
                                     "repo_paths": {"api": str(self.repo)}}))
        workflow.check_related_budgets(value, "api", current)

    def test_input_snapshot_rejects_symlink_into_excluded_tree(self):
        secret = self.repo / "secret"
        secret.mkdir()
        (secret / "input.txt").write_text("private")
        alias = self.repo / "alias"
        alias.symlink_to(secret, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.snapshot_inputs([str(alias / "input.txt")], self.run / "inputs", self.repo, ["secret"])
        self.assertFalse((self.run / "inputs").exists())

    def test_inherited_exclusions_project_from_alternate_repository_spelling(self):
        alias = self.repo.with_name(self.repo.name.upper())
        if not alias.is_dir():
            self.skipTest("filesystem distinguishes case")
        private = self.repo / "private"
        private.mkdir()
        protected_spellings = {private, private.resolve()}
        value = workflow.with_read_policy(self.c, ((str(alias), ("private",)),))
        listdir = os.listdir

        def guarded(directory):
            self.assertNotIn(Path(directory), protected_spellings, "listed excluded repository directory")
            return listdir(directory)

        with patch.object(os, "listdir", guarded):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.source_names(value, "api").files({"private/child": state.MISSING})

    def test_repo_review_budget_uses_continuity_allowance(self):
        continuity = {"used_passes": 10, "effective_limit": 12}
        with patch.object(workflow, "budget_continuity", return_value=continuity):
            limit, grants = workflow.review_budget([], self.contract, self.c, "api")
        self.assertEqual((2, []), (limit, grants))

    def test_declared_successor_requires_budget_continuity(self):
        self.c["successor_scopes"] = [{"repo": "api", "slice_id": "s2", "work_item": "work-1"}]
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "requires matching budget continuity"):
            workflow.contract(self.contract)

    def test_slice_history_digest_changes_when_an_earlier_state_changes(self):
        prior = self.root / "prior-slice"
        directory = prior / "api/slices/s1"
        directory.mkdir(parents=True)
        source = prior / "contract.json"
        source.write_text(json.dumps({"schema_version": 2, "workflow": "fix", "run_id": prior.name,
                                      "repos": ["api"], "repo_paths": {"api": str(self.repo)}}))
        base = {"schema_version": 2, "run_id": prior.name, "repo": "api", "slice_id": "s1",
                "review_fix_count": 0, "artifact_hashes": {str(source): workflow.sha(source)}}
        first = directory / "state-1.json"
        first.write_text(json.dumps({**base, "status": "implemented", "note": "original"}))
        latest = directory / "state-2.json"
        latest.write_text(json.dumps({**base, "status": "pre-review-passed"}))
        before = workflow.audit_slice_history(source, "api", "s1")
        first.write_text(json.dumps({**base, "status": "implemented", "note": "changed"}))
        after = workflow.audit_slice_history(source, "api", "s1")
        self.assertEqual(before["state_sha256"], after["state_sha256"])
        self.assertNotEqual(before["history_sha256"], after["history_sha256"])

    def test_successor_review_base_binds_history_and_first_touch(self):
        self.ready()
        self.implement()
        audit = workflow.validate_history(self.contract, "api")
        latest = state.load(audit["state_path"])
        value = copy.deepcopy(self.c)
        value["budget_continuity"] = [{"repo": "api", "source_contract_path": self.contract,
                                      "source_state_sha256": audit["state_sha256"],
                                      "source_history_sha256": audit["history_sha256"]}]
        value["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(self.base)}
        seals = workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))
        self.assertIn(audit["state_path"], seals)
        with self.assertRaisesRegex(ValueError, "Review omits predecessor changes"):
            workflow.successor_review_base(value, "api", self.contract, [], str(self.base))
        value["original_review_base"]["initial_manifest"] = latest["source_manifest"]
        with self.assertRaisesRegex(ValueError, "initial manifest differs"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))
        value["original_review_base"]["initial_manifest"] = latest["initial_manifest"]
        (self.base / "source.txt").write_text("substituted")
        with self.assertRaisesRegex(ValueError, "first-touch record differs"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))

    def test_successor_review_transition_uses_predecessor_base(self):
        self.ready()
        self.implement()
        predecessor = self.contract
        audit = workflow.validate_history(predecessor, "api")
        latest = state.load(audit["state_path"])
        old_baseline = self.base
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["from_review"] = True
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        workflow.contract(self.contract)
        self.c["original_review_base"]["initial_manifest"] = latest["source_manifest"]
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "initial manifest differs"):
            workflow.contract(self.contract)
        self.c["original_review_base"]["initial_manifest"] = latest["initial_manifest"]
        self.save("contract.json", self.c)
        self.base = old_baseline
        self.ready()
        matrix = self.save("successor-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "expected output",
            "status": "unverified", "reason": "independent assessment pending", "evidence_paths": []}]))
        self.move("pre-review-passed", matrix_path=matrix, pre_review_evidence_paths=[self.evidence("early.tests")])
        review_path = self.review()
        with self.assertRaisesRegex(ValueError, "Successor review packet needs an absolute path"):
            self.move("reviewed", review_path=review_path)
        packet = self.run / "review-packet"
        workflow.packet(self.contract, "api", self.scope, str(old_baseline), str(packet))
        review = state.load(review_path)
        review["packet_path"] = str(packet / "index.json")
        review["packet_sha256"] = workflow.sha(review["packet_path"])
        Path(review_path).write_text(json.dumps(review))
        delta_path = packet / "delta.json"
        saved_delta = delta_path.read_bytes()
        delta_path.write_text(json.dumps({"repo_path": str(self.repo), "diff_base": "baseline", "changes": []}))
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.move("reviewed", review_path=review_path)
        delta_path.write_bytes(saved_delta)
        index_path = packet / "index.json"
        saved_index = index_path.read_bytes()
        delta = state.load(delta_path)
        delta["changes"] = []
        delta_path.write_text(json.dumps(delta))
        index = state.load(index_path)
        index["artifact_hashes"][str(delta_path)] = workflow.sha(delta_path)
        index_path.write_text(json.dumps(index))
        review["packet_sha256"] = workflow.sha(index_path)
        Path(review_path).write_text(json.dumps(review))
        with self.assertRaisesRegex(ValueError, "packet delta differs"):
            self.move("reviewed", review_path=review_path)
        delta_path.write_bytes(saved_delta)
        index_path.write_bytes(saved_index)
        review["packet_sha256"] = workflow.sha(index_path)
        Path(review_path).write_text(json.dumps(review))
        reviewed = self.move("reviewed", review_path=review_path)
        self.assertEqual(workflow.sha(predecessor), reviewed["artifact_hashes"][predecessor])
        self.assertEqual(workflow.sha(audit["state_path"]), reviewed["artifact_hashes"][audit["state_path"]])
        delta = state.load(packet / "delta.json")
        self.assertEqual(["source.txt"], [entry["path"] for entry in delta["changes"]])
        self.assertEqual(state.file_state(self.source), delta["changes"][0]["after"])

    def test_successor_review_base_rejects_unrecorded_blocked_edit(self):
        self.ready()
        self.implement()
        self.source.write_text("unrecorded edit\n")
        self.move("blocked", reason="Interrupted before repair was recorded")
        audit = workflow.validate_history(self.contract, "api")
        latest = state.load(audit["state_path"])
        value = copy.deepcopy(self.c)
        value["budget_continuity"] = [{"repo": "api", "source_contract_path": self.contract,
                                      "source_state_sha256": audit["state_sha256"],
                                      "source_history_sha256": audit["history_sha256"]}]
        value["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(self.base)}
        with self.assertRaisesRegex(ValueError, "unrecorded changes after the last repair"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))

    def test_successor_review_base_rejects_unrecorded_reversion(self):
        self.ready()
        self.implement()
        self.source.write_text("before\n")
        self.move("blocked", reason="Source was reverted without recording a repair")
        audit = workflow.validate_history(self.contract, "api")
        latest = state.load(audit["state_path"])
        value = copy.deepcopy(self.c)
        value["budget_continuity"] = [{"repo": "api", "source_contract_path": self.contract,
                                      "source_state_sha256": audit["state_sha256"],
                                      "source_history_sha256": audit["history_sha256"]}]
        value["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(self.base)}
        with self.assertRaisesRegex(ValueError, "unrecorded changes after the last repair"):
            workflow.successor_review_base(value, "api", self.contract, ["source.txt"], str(self.base))

    def test_successor_implementation_keeps_old_base_after_new_edit(self):
        self.ready()
        self.implement()
        predecessor = self.contract
        latest = state.load(workflow.validate_history(predecessor, "api")["state_path"])
        old_baseline = self.base
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        self.base = old_baseline
        self.ready()
        self.source.write_text("edited again by successor\n")
        matrix = self.save("successor-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "expected output",
            "status": "unverified", "reason": "independent assessment pending", "evidence_paths": []}]))
        event = self.move("implemented", matrix_path=matrix)
        self.assertEqual(str(old_baseline), event["baseline_dir"])
        self.assertNotEqual(event["initial_manifest"], latest["initial_manifest"])

    def test_successor_initialization_refuses_unattributed_edit_in_old_scope(self):
        self.ready()
        self.implement()
        predecessor = self.contract
        latest = state.load(workflow.validate_history(predecessor, "api")["state_path"])
        old_baseline = self.base
        self.source.write_text("someone else's work\n")
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": latest["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        self.base = old_baseline
        with self.assertRaisesRegex(ValueError, "startup differs from predecessor on scoped paths"):
            self.move("initialized")
        self.assertFalse((self.run / "api/state-1.json").exists())

    def test_slice_history_checks_repeated_seals_once_and_rechecks_freshness(self):
        prior = self.root / "prior-slice"
        directory = prior / "api/slices/s1"
        directory.mkdir(parents=True)
        source = prior / "contract.json"
        source.write_text(json.dumps({"schema_version": 2, "workflow": "fix", "run_id": prior.name,
                                      "repos": ["api"], "repo_paths": {"api": str(self.repo)}}))
        proof = prior / "proof.txt"
        proof.write_text("proof")
        base = {"schema_version": 2, "run_id": prior.name, "repo": "api", "slice_id": "s1",
                "review_fix_count": 0, "artifact_hashes": {str(source): workflow.sha(source),
                                                            str(proof): workflow.sha(proof)}}
        statuses = ["implemented", "pre-review-passed", "reviewed", "accepted"]
        statuses += ["edited-unverified", "pre-review-passed", "reviewed", "accepted"] * 9
        for index, status in enumerate(statuses, 1):
            (directory / f"state-{index}.json").write_text(json.dumps({**base, "status": status}))
        original_sha = workflow.guarded_sha
        proof_reads = []
        def count_sha(path, value):
            if Path(path) == proof:
                proof_reads.append(path)
            return original_sha(path, value)
        with patch.object(workflow, "guarded_sha", side_effect=count_sha):
            workflow.audit_slice_history(source, "api", "s1")
        self.assertEqual(2, len(proof_reads))
        conflicting = directory / "state-2.json"
        saved = conflicting.read_text()
        event = json.loads(saved)
        event["artifact_hashes"][str(proof)] = "0" * 64
        conflicting.write_text(json.dumps(event))
        with self.assertRaisesRegex(ValueError, "Conflicting immutable artifact seals"):
            workflow.audit_slice_history(source, "api", "s1")
        conflicting.write_text(saved)
        proof_reads.clear()
        def change_after_first_observation(path, value):
            digest = count_sha(path, value)
            if Path(path) == proof and len(proof_reads) == 1:
                proof.write_text("changed")
            return digest
        with patch.object(workflow, "guarded_sha", side_effect=change_after_first_observation):
            with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
                workflow.audit_slice_history(source, "api", "s1")

    def test_repo_history_rechecks_cached_seals_before_returning(self):
        self.ready()
        self.implement()
        event = workflow.history(self.run / "api")[-1][2]
        proof = next(Path(path) for path in event["artifact_hashes"] if path.endswith(".log"))
        original = workflow.guarded_sha
        observations = []
        def change_after_first_read(path, value):
            digest = original(path, value)
            if Path(path) == proof:
                observations.append(path)
                if len(observations) == 1:
                    proof.write_text("changed during audit")
            return digest
        with patch.object(workflow, "guarded_sha", side_effect=change_after_first_read):
            with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
                workflow.validate_history(self.contract, "api")

    def test_budget_continuity_preserves_human_decision_and_rejects_changed_source(self):
        prior = self.root / "prior-run"
        prior.mkdir()
        contract = prior / "contract.json"
        contract.write_text(json.dumps({"schema_version": 2, "workflow": "fix", "run_id": "prior-run",
                                        "repos": ["api"], "repo_paths": {"api": str(self.repo)}}))
        directory = prior / "api" / "slices" / "s2"
        directory.mkdir(parents=True)
        source = directory / "state-1.json"
        source.write_text(json.dumps({"schema_version": 2, "run_id": "prior-run", "repo": "api",
                                      "slice_id": "s2", "status": "implemented",
                                      "review_fix_count": 0,
                                      "artifact_hashes": {str(contract): workflow.sha(contract)}}))
        decision = self.root / "decision.txt"
        decision.write_text("User decision: 10 of 12")
        item = {"repo": "api", "slice_id": "s2", "source_slice_id": "s2", "approved_by": "user",
                "work_item": "work-1", "user_authorization": "10 of 12", "reason": "reconciled history",
                "approved_at": "2026-01-01T00:00:00Z", "used_passes": 10, "effective_limit": 12,
                "source_contract_path": str(contract), "source_contract_sha256": workflow.sha(contract),
                "source_state_path": str(source), "source_state_sha256": workflow.sha(source),
                "decision_path": str(decision), "decision_sha256": workflow.sha(decision)}
        self.c["budget_continuity"] = [item]
        self.c["successor_scopes"] = [{"repo": "api", "slice_id": "s2", "work_item": "work-1"}]
        self.save("contract.json", self.c)
        workflow.contract(self.contract)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-history",
                                 "--contract", str(contract), "--repo", "api", "--slice", "s2"],
                                capture_output=True, text=True, check=True)
        audit = json.JSONDecoder().raw_decode(result.stdout)[0]
        self.assertEqual((str(source), 0), (audit["state_path"], audit["review_fix_count"]))
        item["source_history_sha256"] = audit["history_sha256"]
        workflow.budget_continuity(self.c, "api", self.contract, "s2")
        item["source_history_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "Slice history SHA-256 mismatch"):
            workflow.budget_continuity(self.c, "api", self.contract, "s2")
        item["source_history_sha256"] = audit["history_sha256"]
        self.assertEqual(2, item["effective_limit"] - workflow.budget_continuity(
            self.c, "api", self.contract, "s2")["used_passes"])
        original = source.read_bytes()
        source.write_text("{}")
        with self.assertRaisesRegex(ValueError, "state seal mismatch"):
            workflow.budget_continuity(self.c, "api", self.contract, "s2")
        source.write_bytes(original)
        decision.write_text("modified")
        with self.assertRaisesRegex(ValueError, "decision seal mismatch"):
            workflow.budget_continuity(self.c, "api", self.contract, "s2")

    def test_validate_contract_rejects_foreign_slice_schedule(self):
        schedule = self.save("foreign-schedule.json", {"schema_version": 2, "run_id": "another-run", "repo": "api"})
        self.c["slice_schedules"] = {"api": {"path": schedule, "sha256": workflow.sha(schedule)}}
        self.save("contract.json", self.c)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-contract", "--contract", self.contract],
                                capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("not bound to this run/repo", result.stderr)

    def test_deferred_cross_repo_assessment_preserves_local_and_legacy_requirements(self):
        local_a = {"id": "a.local", "mandatory": True, "repos": ["a"]}
        local_b = {"id": "b.local", "mandatory": True, "repos": ["b"]}
        cross = {"id": "cross", "mandatory": True, "repos": ["a", "b"]}
        value = {"criteria": [local_a, local_b, cross]}
        self.assertEqual(["a.local", "cross"], [x["id"] for x in workflow.criteria_for(value, "a")])
        cross["assessment_repo"] = "b"
        self.assertEqual(["a.local"], [x["id"] for x in workflow.criteria_for(value, "a")])
        self.assertEqual(["b.local", "cross"], [x["id"] for x in workflow.criteria_for(value, "b")])

    def test_fix_amendment_criteria_preserve_contract_ids_and_repo_order(self):
        value = copy.deepcopy(self.c)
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

    def test_fix_amendment_request_checks_user_and_all_history_anchors(self):
        criterion = {**self.c["criteria"][0], "id": "additional"}
        state_path = self.save("api/state-1.json", {
            "at": "2026-01-01T00:00:00Z", "source_manifest": "manifest",
            "scope": [], "source_scope": [], "excludes": [],
        })
        audit = {"state_path": state_path, "state_sha256": workflow.sha(state_path),
                 "history_sha256": "history"}
        request = {"schema_version": 2, "run_id": self.c["run_id"], "workflow": "fix",
                   "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                   "previous_states": {"api": {"path": state_path, "sha256": audit["state_sha256"],
                                                "history_sha256": "history"}},
                   "approved_by": "user", "decision": "approve", "user_question": "Add the missing requirement?",
                   "user_answer": "Yes", "reason": "The original brief includes it",
                   "approved_at": "2026-01-02T00:00:00Z", "criteria": [criterion]}
        with patch.object(workflow, "validate_history", return_value=audit), patch.object(workflow, "fresh"):
            workflow.validate_fix_amendment_request(self.contract, self.c, request, None)
            for changes in ({"approved_by": "agent"}, {"decision": "reject"}, {"previous_states": {}},
                            {"contract_sha256": "wrong"}, {"run_id": "foreign"}):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    workflow.validate_fix_amendment_request(self.contract, self.c, {**request, **changes}, None)
            start = {"run_id": self.c["run_id"], "phase_id": "check", "repo": "api",
                     "phase": "gates", "event": "phase-start", "at": "2026-01-01T00:00:00Z"}
            self.save("telemetry/check-start.json", start)
            with self.assertRaisesRegex(ValueError, "open phase"):
                workflow.validate_fix_amendment_request(self.contract, self.c, request, None)
            self.save("telemetry/check-end.json", {**start, "event": "phase-end", "repo": "other"})
            with self.assertRaisesRegex(ValueError, "invalid phase"):
                workflow.validate_fix_amendment_request(self.contract, self.c, request, None)
            self.save("telemetry/check-end.json", {**start, "event": "phase-end"})
            workflow.validate_fix_amendment_request(self.contract, self.c, request, None)

    def test_cross_repo_proof_honors_dependency_exclusions(self):
        web = self.root / "web"
        web.mkdir()
        subprocess.run(["git", "init", "-q", str(web)], check=True)
        (web / "source.txt").write_text("tracked")
        subprocess.run(["git", "-C", str(web), "add", "source.txt"], check=True)
        (web / "generated").mkdir()
        (web / "generated/output.txt").write_text("ignored output")
        dependency = self.save("web-manifest.json", state.capture(web, ["source.txt"], ["generated"]))
        self.save("web/state-1.json", {"status": "initialized", "source_scope": ["source.txt"],
                                       "excludes": ["generated"]})
        value = copy.deepcopy(self.c)
        value["repos"].append("web")
        value["repo_paths"]["web"] = str(web)
        value["criteria"][0]["repos"].append("web")
        value["_contract_path"] = self.contract
        record_path = self.evidence("fix.ac-1")
        record = state.load(record_path)
        record["dependency_manifests"] = {"web": dependency}
        self.save(str(Path(record_path).relative_to(self.run)), record)
        workflow.proof(value, "api", record_path, state.checked_manifest(record["after_manifest"]), "fix.ac-1")
        del value["_contract_path"]
        with self.assertRaisesRegex(ValueError, "source states differ"):
            workflow.proof(value, "api", record_path, state.checked_manifest(record["after_manifest"]), "fix.ac-1")

    def test_deferred_cross_repo_contract_rejects_wrong_owner_and_missing_local_criterion(self):
        other = self.root / "other"
        other.mkdir()
        self.c["repos"].append("web")
        self.c["repo_paths"]["web"] = str(other)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            self.c[group]["web"] = copy.deepcopy(self.c[group]["api"])
        self.c["required_passes"]["web"] = ["logic"]
        template = copy.deepcopy(self.c["criteria"][0])
        template.update(id="cross", repos=["api", "web"], assessment_repo="api")
        self.c["criteria"].append(template)
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "last participating repo"):
            workflow.contract(self.contract)
        template["assessment_repo"] = "web"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "local criterion for web"):
            workflow.contract(self.contract)
        local = copy.deepcopy(template)
        local.update(id="web.local", repos=["web"])
        del local["assessment_repo"]
        self.c["criteria"].append(local)
        self.save("contract.json", self.c)
        workflow.contract(self.contract)

    def test_final_owner_cannot_omit_deferred_criterion_from_assessment(self):
        self.c["repos"].append("web")
        local = copy.deepcopy(self.c["criteria"][0])
        local.update(id="web.local", repos=["web"])
        cross = copy.deepcopy(local)
        cross.update(id="cross", repos=["api", "web"], assessment_repo="web")
        self.c["criteria"].extend([local, cross])
        assessment = self.save("incomplete-assessment.json", self.artifact(
            repo="web", producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "web.local"}]))
        with self.assertRaisesRegex(ValueError, "Missing acceptance assessment"):
            workflow.assessment(self.c, "web", assessment, state.checked_manifest(self.initial))








    def test_transition_recovers_after_partial_publication(self):
        self.move("initialized")
        first = self.run / "api/state-1.json"
        original = first.read_bytes()
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        request = self.save("ready-request.json", {"status": "ready", "source_manifest": self.initial,
                            "scope_path": self.scope, "baseline_dir": str(self.base), "preflight_path": preflight})
        output = self.run / "api/state-2.json"
        publish = state.publish_once

        def interrupted(path, writer, **kwargs):
            def partial(handle):
                handle.write(b'{"status":')
                handle.flush()
                raise OSError("partial write")
            return publish(path, partial, **kwargs)

        with patch.object(state, "publish_once", interrupted):
            with self.assertRaisesRegex(OSError, "partial write"):
                workflow.transition(self.contract, "api", request, str(output))
        self.assertFalse(output.exists())
        self.assertEqual(original, first.read_bytes())
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["states"])
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                                 "--repo", "api", "--file", request, "--out", str(output)],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "validate-history", "--contract",
                                 self.contract, "--repo", "api"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(2, json.JSONDecoder().raw_decode(result.stdout)[0]["states"])

    def test_transition_rejects_caller_supplied_fix_amendment_registration(self):
        self.ready()
        for field in ("fix_requirement_amendment_path", "fix_requirement_amendment_sha256",
                      "fix_requirement_amendment_applied"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "certified lifecycle fields"):
                self.move("implemented", **{field: "forged"})

    def test_capped_context_skips_amendment_registration_events(self):
        events = [(1, Path("state-1.json"), {"status": "needs-fix"}),
                  (2, Path("state-2.json"), {"status": "capped"}),
                  (3, Path("state-3.json"), {"status": "capped", "fix_requirement_amendment_applied": True})]
        self.assertEqual("needs-fix", workflow.prior_lifecycle_event(events)[2]["status"])
        self.assertEqual(Path("state-1.json"), workflow.prior_lifecycle_event(events)[1])

    def test_fix_amendment_history_detects_modified_registered_approval(self):
        self.ready()
        audit = workflow.validate_history(self.contract, "api")
        criterion = {**self.c["criteria"][0], "id": "additional"}
        approval = {"schema_version": 2, "run_id": self.c["run_id"], "workflow": "fix",
                    "contract_sha256": workflow.sha(self.contract), "previous_amendment_sha256": None,
                    "previous_states": {"api": {"path": audit["state_path"], "sha256": audit["state_sha256"],
                                                 "history_sha256": audit["history_sha256"]}},
                    "approved_by": "user", "decision": "approve", "user_question": "Add requirement?",
                    "user_answer": "Yes", "reason": "Original brief", "approved_at": datetime.now(timezone.utc).isoformat(),
                    "criteria": [criterion]}
        amendment = self.save("requirement-amendments/1.json", approval)
        events = workflow.history(self.run / "api")
        previous = events[-1][2]
        registration = {**previous, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
                        "fix_requirement_amendment_applied": True,
                        "fix_requirement_amendment_path": amendment,
                        "fix_requirement_amendment_sha256": workflow.sha(amendment),
                        "artifact_hashes": {**previous["artifact_hashes"], amendment: workflow.sha(amendment),
                                            **{str(path): workflow.sha(path) for _, path, _ in events}}}
        self.save(f"api/state-{len(events) + 1}.json", registration)
        self.assertEqual(["additional"], [c["id"] for record in workflow.fix_amendment_records(self.contract, self.c)
                                          for c in record["criteria"]])
        Path(amendment).write_text("{}")
        with self.assertRaisesRegex(ValueError, "seal mismatch"):
            workflow.fix_amendment_records(self.contract, self.c)

    def test_guarded_history_ignores_disappearing_temporary_file(self):
        self.move("initialized")
        directory = self.run / "api"
        temporary = directory / (".ship-write-" + "a" * 32 + ".tmp")
        temporary.write_bytes(b"partial")
        original_stat = os.stat

        def disappearing(path, *args, **kwargs):
            if path == temporary.name and kwargs.get("dir_fd") is not None:
                temporary.unlink()
            return original_stat(path, *args, **kwargs)

        with patch.object(os, "stat", disappearing):
            events = workflow.guarded_history(directory, self.c)
        self.assertEqual(1, len(events))

        state_path = directory / "state-1.json"
        def missing_state(path, *args, **kwargs):
            if path == state_path.name and kwargs.get("dir_fd") is not None:
                raise FileNotFoundError(path)
            return original_stat(path, *args, **kwargs)

        with patch.object(os, "stat", missing_state), self.assertRaises(FileNotFoundError):
            workflow.guarded_history(directory, self.c)




    def test_gate_evidence_correction_preserves_history(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        original = self.evidence("gate.tests")
        self.move("gates-passed", gate_evidence_paths=[original])
        replacement = self.evidence("gate.tests")
        with self.assertRaisesRegex(ValueError, "gate correction reason"):
            self.move("gates-passed", gate_evidence_paths=[replacement])
        with self.assertRaisesRegex(ValueError, "replacement evidence"):
            self.move("gates-passed", gate_evidence_paths=[original], gate_correction_reason="wrong metadata")
        corrected = self.move("gates-passed", gate_evidence_paths=[replacement],
                              gate_correction_reason="correct metadata")
        self.assertEqual([replacement], corrected["gate_evidence_paths"])
        self.assertIn(original, corrected["artifact_hashes"])
        self.assertIn(replacement, corrected["artifact_hashes"])
        self.assertEqual(0, corrected["review_fix_count"])

    def test_fresh_projects_nested_repo_exclusions_before_git_lists_tracked_files(self):
        nested = self.repo / "nested"
        protected = nested / "private"
        protected.mkdir(parents=True)
        (protected / "tracked.txt").write_text("fixture")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        recorded = state.capture(self.repo, [], read_excludes=["nested/private"])
        source = self.save("nested-excluded-manifest.json", recorded)
        value = {**self.c, "repo_paths": {**self.c["repo_paths"], "nested": str(nested)},
                 "read_excludes": {"nested": ["private"]}}
        run = subprocess.run

        def observe(args, **kwargs):
            result = run(args, **kwargs)
            if "ls-files" in args:
                self.assertNotIn(b"nested/private/tracked.txt", result.stdout)
            return result

        with patch.object(subprocess, "run", side_effect=observe):
            self.assertEqual(recorded, workflow.fresh(value, "api", source, []))

    def test_fresh_applies_sibling_policy_to_git_pointers_and_scope_files(self):
        sibling = self.root / "sibling"
        private = sibling / "private"
        private.mkdir(parents=True)
        (private / "scope.json").write_text("[]")
        scope = self.run / "scope-alias.json"
        scope.symlink_to(private / "scope.json")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        original = self.save("sibling-manifest.json", state.capture(self.repo, []))
        value = {**self.c, "repo_paths": {**self.c["repo_paths"], "sibling": str(sibling)},
                 "read_excludes": {"sibling": ["private"]}}
        self.assertEqual(state.checked_manifest(original), workflow.fresh(value, "api", original, []))
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.scope_input(scope, value)
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(private / "index")}), \
                patch.object(subprocess, "run", side_effect=AssertionError("Git ran with a forbidden index")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.fresh(value, "api", original, [])

    def test_legacy_alias_manifest_can_continue_without_rewriting_review(self):
        if not (self.repo / "SOURCE.TXT").exists():
            self.skipTest("filesystem distinguishes case")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
        self.source.rename(self.repo / "rename.tmp")
        (self.repo / "rename.tmp").rename(self.repo / "SOURCE.TXT")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)

        def legacy_manifest(label):
            current = state.capture(self.repo, [], read_excludes=["private"])
            current.pop("fingerprint")
            current["files"]["SOURCE.TXT"] = current["files"]["source.txt"]
            return self.save(label, {**current, "fingerprint": state.digest(current)})

        initial = legacy_manifest("legacy-initial.json")
        self.move("initialized", source_manifest=initial)
        preflight = self.save("preflight.json", self.artifact(
            status="passed", evidence_paths=[self.evidence("env.runtime", "static", source=initial)]))
        self.move("ready", preflight_path=preflight, source_manifest=initial)
        self.scope = self.save("alias-scope.json", ["source.txt", "SOURCE.TXT"])
        self.implement()
        reviewed_source = legacy_manifest("legacy-reviewed.json")
        review_path = self.review()
        review = state.load(review_path)
        review["source_fingerprint"] = state.checked_manifest(reviewed_source)["fingerprint"]
        review["coverage"]["read"] = ["SOURCE.TXT"]
        self.save("round-1-findings.json", review)
        self.move("reviewed", source_manifest=reviewed_source, review_path=review_path)
        state_path = self.run / "api/state-5.json"
        history = {path: Path(path).read_bytes() for path in [initial, reviewed_source, review_path, state_path]}
        self.assertTrue(workflow.review_budget_status(self.contract, "api")["source_matches_state"])
        unowned = self.repo / "unowned.txt"
        unowned.write_text("concurrent change")
        with self.assertRaisesRegex(ValueError, "Changes outside touched scope"):
            self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        unowned.unlink()
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(history, {path: Path(path).read_bytes() for path in history})

    def test_full_lifecycle_and_cli_completion(self):
        self.ready()
        self.implement()
        self.verify()
        result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "complete", "--contract", self.contract,
                                 "--out", str(self.run / "completion.json")], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        certificate = state.load(self.run / "completion.json")
        self.assertEqual("completed", certificate["status"])
        self.assertEqual({"standard_limit": 3, "granted_additional_passes": 0, "effective_limit": 3,
                          "used_passes": 0, "extra_passes_used": 0, "grants": []},
                         certificate["repos"]["api"]["review_budget"])
        history_before = [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))]
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(history_before,
                         [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))])
        with self.assertRaises(FileExistsError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_ship_checker_required_and_snapshot_preserved(self):
        plan = self.root / "plan.md"
        plan.write_text("approved requirement")
        snapshot = self.run / "approved-plan.md"
        snapshot.write_bytes(plan.read_bytes())
        self.c.update(workflow="ship", plan_path=str(plan), approved_snapshot=str(snapshot), plan_sha256=workflow.sha(plan))
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        bad = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True, criteria=[]))
        with self.assertRaisesRegex(ValueError, "self-certified"):
            self.move("verified", assessment_path=bad)
        good = self.save("checker.json", self.artifact(producer="checker", requirements_match=True, criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified", "reason": "exact requirement",
            "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=good)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        plan.write_text("changed requirement")
        with self.assertRaisesRegex(ValueError, "plan changed"):
            workflow.contract(self.contract)

    def test_preflight_blocker_prevents_implementation(self):
        self.move("initialized")
        pre = self.save("preflight.json", self.artifact(status="blocked", reason="isolated DB unavailable"))
        self.move("preflight-blocked", preflight_path=pre, reason="isolated DB unavailable")
        self.assertEqual("before\n", self.source.read_text())
        with self.assertRaises((ValueError, TypeError)):
            self.move("implemented", matrix_path="missing")
        with self.assertRaises(ValueError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_wrong_evidence_kind_producer_repo_and_hash(self):
        initial = state.checked_manifest(self.initial)
        for changes, message in [({"kind": "static"}, "kind"), ({"producer": "implementer"}, "independently"),
                                 ({"repo": "other"}, "run/repo"), ({"run_id": "other"}, "run/repo"),
                                 ({"artifact_hashes": {}}, "hashes")]:
            p = self.evidence("gate.tests", source=self.initial)
            record = state.load(p)
            record.update(changes)
            self.save(Path(p).name, record)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                workflow.proof(self.c, "api", p, initial, "gate.tests", "orchestrator")

    def test_clean_review_does_not_prove_original_scenario(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        a = self.save("bad-assessment.json", self.artifact(producer="orchestrator", requirements_match=True, criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "met", "verification": "failed", "reason": "null still wrong",
            "evidence_paths": [self.evidence("fix.ac-1", status="failed")]}]))
        with self.assertRaisesRegex(ValueError, "not met and verified"):
            self.move("verified", assessment_path=a)

    def test_stale_review_and_post_checker_edit_block_completion(self):
        self.ready()
        self.implement()
        self.verify()
        self.source.write_text("later edit\n")
        with self.assertRaisesRegex(ValueError, "Stale"):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_unregistered_edit_detected(self):
        self.ready()
        # Explicit dependency recorded in initial manifest but not writable scope.
        extra = self.repo / "consumer.txt"
        extra.write_text("outside scope")
        self.save("scope.json", ["source.txt", "consumer.txt"])
        self.source.write_text("after")
        # Initial manifest does not include this dependency; union comparison still catches it.
        self.save("scope.json", ["source.txt"])
        # Non-git captures require explicit dependency scope, use direct fixture manifest.
        old = state.checked_manifest(self.initial)
        current = state.capture(self.repo, ["source.txt", "consumer.txt"])
        p = self.save("extra-source.json", current)
        request = self.save("extra-request.json", {"status": "implemented", "source_manifest": p, "scope_path": self.scope})
        with self.assertRaises(ValueError):
            workflow.transition(self.contract, "api", request, str(self.run / "api/state-3.json"))
        self.assertNotEqual(old, current)

    def test_review_requires_coverage_and_mandatory_passes(self):
        self.ready()
        self.implement()
        for coverage in ({"read": [], "skipped": [], "mandatory_passes": []},
                         {"read": ["source.txt"], "skipped": [], "mandatory_passes": []}):
            p = self.review()
            record = state.load(p)
            record["coverage"] = coverage
            self.save(Path(p).name, record)
            with self.assertRaises(ValueError):
                self.move("reviewed", review_path=p)

    def test_missing_gate_and_matrix_cannot_pass(self):
        self.ready()
        bad = self.save("bad-matrix.json", self.artifact(criteria=[]))
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            self.move("implemented", matrix_path=bad)
        self.implement()
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "Missing check"):
            self.move("gates-passed", gate_evidence_paths=[])

    def test_all_required_gate_evidence_is_needed_for_completion(self):
        argv = [sys.executable, "-I", "-B", "-c", "print('verified')"]
        self.c["required_gates"]["api"] = [
            {"id": "gate.tests", "kind": "empirical", "argv": argv, "verification": "exit zero"},
            {"id": "gate.legacy", "kind": "empirical", "command": shlex.join(argv), "verification": "exit zero"},
        ]
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        output = self.run / "gate-output"
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
            "gates", "--contract", self.contract, "--repo", "api", "--scope", self.scope,
            "--out-dir", str(output), "--phase-id", "mixed"], capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertIn("gate.legacy: unsupported", result.stdout)
        first = str(output / "gate.tests-record.json")
        request = self.save("incomplete-gates.json", {"status": "gates-passed",
            "source_manifest": self.capture("gate-source.json"), "scope_path": self.scope,
            "baseline_dir": str(self.base), "gate_evidence_paths": [first]})
        next_state = self.run / "api" / f"state-{len(workflow.history(self.run / 'api')) + 1}.json"
        transition = [sys.executable, "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                      "--repo", "api", "--file", request, "--out", str(next_state)]
        result = subprocess.run(transition, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Missing check: gate.legacy", result.stderr)
        certificate = self.run / "completion.json"
        complete = [sys.executable, "-I", "-B", str(SCRIPT), "complete", "--contract", self.contract,
                    "--out", str(certificate)]
        result = subprocess.run(complete, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("Repo not verified", result.stderr)
        self.assertFalse(certificate.exists())
        before = self.capture("legacy-before.json")
        executed = subprocess.run(argv, cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(0, executed.returncode)
        log = self.run / "legacy.log"
        log.write_text(executed.stdout + executed.stderr)
        after = self.capture("legacy-after.json")
        evidence_input = self.save("legacy-input.json", {"kind": "empirical", "status": "passed",
            "producer": "orchestrator", "command": shlex.join(argv), "exit_code": executed.returncode,
            "environment": "fixture", "data_scope": "fixture", "before_manifest": before,
            "after_manifest": after, "artifact_paths": [str(log)],
            "claims": [{"id": "gate.legacy", "assertion": "command exited zero"}]})
        second = str(self.run / "legacy-record.json")
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "record-evidence", "--contract",
            self.contract, "--repo", "api", "--file", evidence_input, "--out", second], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        complete_request = state.load(request)
        complete_request["gate_evidence_paths"].append(second)
        complete_request_path = self.save("complete-gates.json", complete_request)
        transition[transition.index("--file") + 1] = complete_request_path
        result = subprocess.run(transition, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        assessment = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario checked", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        result = subprocess.run(complete, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("completed", state.load(certificate)["status"])

    def test_review_fix_rounds_proof_and_counters(self):
        self.ready()
        self.implement()

        def finding(identifier):
            return {"id": identifier, "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                    "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                    "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                    "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}

        def source_proof(identifier, name):
            proof_path = self.evidence("fix.ac-1")
            proof = state.load(proof_path)
            proof["claims"] = [{"id": identifier, "assertion": "observable fix verified"}]
            proof["artifact_paths"].append(str(self.source))
            proof["artifact_hashes"] = workflow.seal_files(
                [proof["before_manifest"], proof["after_manifest"], *proof["artifact_paths"]]
            )
            return self.save(name, proof)

        first_finding = finding("api-1")
        self.move("needs-fix", review_path=self.review([first_finding]))
        self.source.write_text("fixed round one\n")
        first_proof = source_proof("api-1", "round-1-source-proof.json")
        first_applied = self.save("round-1-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "observable result checked", "verification_kind": "empirical",
            "evidence_paths": [first_proof]}], failed=[], skipped=[]))
        phase = ({"repair_phase_id": self.repair_pair(action="review-fix")}
                 if self.c.get("telemetry_policy") else {})
        event = self.move("edited-unverified", action="review-fix", applied_path=first_applied, **phase)
        self.assertEqual(1, event["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

        second_finding = finding("api-2")
        round_two_review = self.review(
            [second_finding],
            [{"id": "api-1", "status": "resolved", "reason": "round-one fix checked",
              "evidence_paths": [first_proof]}]
        )
        self.move("needs-fix", review_path=round_two_review)
        self.source.write_text("fixed round two\n")
        second_proof = source_proof("api-2", "round-2-source-proof.json")
        second_applied = self.save("round-2-applied.json", self.artifact(round=2, applied=[{
            "id": "api-2", "verified": "observable result checked", "verification_kind": "empirical",
            "evidence_paths": [second_proof]}], failed=[], skipped=[]))
        phase = ({"repair_phase_id": self.repair_pair("repair-round-2", action="review-fix")}
                 if self.c.get("telemetry_policy") else {})
        event = self.move("edited-unverified", action="review-fix", applied_path=second_applied, **phase)
        self.assertEqual(2, event["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        with self.assertRaisesRegex(ValueError, "Stale review fingerprint"):
            self.move("reviewed", review_path=round_two_review)

        r = self.review(dispositions=[{"id": "api-2", "status": "resolved", "reason": "round-two fix checked",
                                      "evidence_paths": [second_proof]}])
        event = self.move("reviewed", review_path=r)
        self.assertEqual(3, event["latest_review_round"])
        self.assertEqual(2, event["review_fix_count"])
        self.assertTrue(Path(first_proof).is_file())
        self.assertTrue(Path(second_proof).is_file())

    def test_source_artifact_can_advance_across_repo_review_fix_and_stale_review_is_rejected(self):
        self.ready()
        self.implement()

        def finding(identifier):
            return {"id": identifier, "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                    "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                    "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                    "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}

        def source_proof(identifier, name):
            manifest = self.capture(name + "-manifest.json")
            record = self.artifact(
                criterion_id="fix.ac-1", claims=[{"id": identifier, "assertion": "source assertion inspected"}],
                kind="static", producer="implementer", status="passed", assertion="source behavior inspected",
                environment="temporary repo fixture", data_scope="source.txt only",
                before_manifest=manifest, after_manifest=manifest, artifact_paths=[str(self.source)],
                artifact_hashes=workflow.seal_files([manifest, str(self.source)])
            )
            return self.save(name + ".json", record)

        self.move("needs-fix", review_path=self.review([finding("api-1")]))
        self.source.write_text("repo fix one\n")
        first_proof = source_proof("api-1", "repo-source-proof-1")
        first_applied = self.save("repo-applied-1.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "source inspection passed", "verification_kind": "static",
            "evidence_paths": [first_proof]}], failed=[], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=first_applied)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

        round_two = self.review(
            [finding("api-2")],
            [{"id": "api-1", "status": "resolved", "reason": "round-one source fix inspected",
              "evidence_paths": [first_proof]}]
        )
        self.move("needs-fix", review_path=round_two)
        self.source.write_text("repo fix two\n")
        second_proof = source_proof("api-2", "repo-source-proof-2")
        second_applied = self.save("repo-applied-2.json", self.artifact(round=2, applied=[{
            "id": "api-2", "verified": "source inspection passed", "verification_kind": "static",
            "evidence_paths": [second_proof]}], failed=[], skipped=[]))
        event = self.move("edited-unverified", action="review-fix", applied_path=second_applied)
        self.assertEqual(2, event["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

        with self.assertRaisesRegex(ValueError, "Stale review fingerprint"):
            self.move("reviewed", review_path=round_two)
        final_review = self.review(dispositions=[{
            "id": "api-2", "status": "resolved", "reason": "round-two source fix inspected",
            "evidence_paths": [second_proof]
        }])
        event = self.move("reviewed", review_path=final_review)
        self.assertEqual(3, event["latest_review_round"])
        self.assertEqual(2, event["review_fix_count"])

    def test_mutated_log_invalidates_immutable_history(self):
        self.ready()
        record = state.load(self.run / "preflight.json")
        log = state.load(record["evidence_paths"][0])["artifact_paths"][0]
        Path(log).write_text("overwritten")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.implement()

    def test_phase_append_only_and_negative_duration(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "implement-1", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        p = self.save("phase-start-request.json", start)
        out = self.run / "telemetry/implement-1-start.json"
        workflow.phase(self.contract, p, str(out))
        with self.assertRaises(FileExistsError):
            workflow.phase(self.contract, p, str(out))
        end = {**start, "event": "phase-end", "status": "passed", "at": "2026-10-11T23:59:59Z"}
        p = self.save("phase-end-request.json", end)
        with self.assertRaisesRegex(ValueError, "Negative"):
            workflow.phase(self.contract, p, str(self.run / "telemetry/implement-1-end.json"))

    def test_phase_end_reason_validated_and_required_by_policy(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "implement-2", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        workflow.phase(self.contract, self.save("s.json", start), str(self.run / "telemetry/implement-2-start.json"))
        end = {**start, "event": "phase-end", "status": "interrupted", "at": "2026-10-12T00:10:00Z"}
        out = str(self.run / "telemetry/implement-2-end.json")
        self.c["telemetry_policy"] = {"repair_phase_required": False, "end_reason_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "needs end_reason"):
            workflow.phase(self.contract, self.save("e.json", end), out)
        with self.assertRaisesRegex(ValueError, "Invalid phase end_reason"):
            workflow.phase(self.contract, self.save("e.json", {**end, "end_reason": "too-long"}), out)
        workflow.phase(self.contract, self.save("e.json", {**end, "end_reason": "unknown"}), out)
        self.assertEqual(state.load(out)["end_reason"], "unknown")

    def test_phase_session_id_autofill_from_env(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-autofill", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-autofill-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "session-abc", "CODEX_THREAD_ID": "thread-abc"}):
            workflow.phase(self.contract, self.save("sess-autofill.json", start), str(out))
        self.assertEqual("session-abc", state.load(out)["session_id"])

    def test_phase_session_id_falls_back_to_thread_env(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-fallback", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-fallback-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "", "CODEX_THREAD_ID": "thread-abc"}):
            workflow.phase(self.contract, self.save("sess-fallback.json", start), str(out))
        self.assertEqual("thread-abc", state.load(out)["session_id"])

    def test_phase_session_id_explicit_preserved(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-explicit", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z",
                 "session_id": "explicit-1"}
        out = self.run / "telemetry/sess-explicit-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "env-1", "CODEX_THREAD_ID": "env-1"}):
            workflow.phase(self.contract, self.save("sess-explicit.json", start), str(out))
        self.assertEqual("explicit-1", state.load(out)["session_id"])

    def test_phase_session_id_invalid_rejected(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-invalid", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z",
                 "session_id": "bad id!"}
        with self.assertRaisesRegex(ValueError, "Invalid phase session_id"):
            workflow.phase(self.contract, self.save("sess-invalid.json", start),
                           str(self.run / "telemetry/sess-invalid-start.json"))

    def test_phase_session_id_empty_without_env(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-none", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-none-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "", "CODEX_THREAD_ID": ""}):
            workflow.phase(self.contract, self.save("sess-none.json", start), str(out))
        self.assertEqual("", state.load(out)["session_id"])

    def test_phase_session_id_invalid_env_empty(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-badenv", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        out = self.run / "telemetry/sess-badenv-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "not valid!", "CODEX_THREAD_ID": ""}):
            workflow.phase(self.contract, self.save("sess-badenv.json", start), str(out))
        self.assertEqual("", state.load(out)["session_id"])

    def test_phase_end_session_id_mismatch_rejected(self):
        start = {"run_id": "run-1", "workflow": "fix", "phase_id": "sess-mismatch", "phase": "implement",
                 "repo": "api", "event": "phase-start", "at": "2026-10-12T00:00:00Z"}
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "sess-a", "CODEX_THREAD_ID": "sess-a"}):
            workflow.phase(self.contract, self.save("sess-mismatch.json", start),
                           str(self.run / "telemetry/sess-mismatch-start.json"))
        end = {**start, "event": "phase-end", "status": "passed", "at": "2026-10-12T00:10:00Z",
               "session_id": "sess-b"}
        with self.assertRaisesRegex(ValueError, "mismatch"):
            workflow.phase(self.contract, self.save("sess-mismatch-end.json", end),
                           str(self.run / "telemetry/sess-mismatch-end.json"))

    def test_phase_from_flags_autofills_identity_and_time(self):
        out = self.run / "telemetry/flags-1-start.json"
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "flags-session", "CODEX_THREAD_ID": ""}):
            workflow.phase_from_flags(self.contract, str(out), phase_id="flags-1",
                                      phase="implement", event="phase-start", repo="api")
        record = state.load(out)
        self.assertEqual("run-1", record["run_id"])
        self.assertEqual("fix", record["workflow"])
        self.assertEqual("flags-session", record["session_id"])
        self.assertEqual("api", record["repo"])
        self.assertEqual("phase-start", record["event"])
        self.assertTrue(record["at"].endswith("+00:00"))
        self.assertEqual(2, record["schema_version"])

    def test_phase_cli_accepts_flags(self):
        out = self.run / "telemetry/cli-phase-start.json"
        env = {**os.environ, "CODEX_SESSION_ID": "cli-session", "CODEX_THREAD_ID": ""}
        result = subprocess.run(
            ["python3", "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
             "--repo", "api", "--phase-id", "cli-phase", "--phase", "review",
             "--event", "phase-start", "--tool-use-id", "call-123", "--out", str(out)],
            capture_output=True, text=True, env=env)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("cli-session", state.load(out)["session_id"])
        self.assertEqual("call-123", state.load(out)["tool_use_id"])

    def test_phase_from_flags_end_without_start_rejected(self):
        out = self.run / "telemetry/no-start-end.json"
        with self.assertRaises((ValueError, FileNotFoundError)):
            workflow.phase_from_flags(self.contract, str(out), phase_id="no-start",
                                      phase="implement", event="phase-end", repo="api",
                                      status="passed", end_reason="done")
        self.assertFalse(out.exists())

    def test_phase_from_flags_invalid_out_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid telemetry output path"):
            workflow.phase_from_flags(self.contract, str(self.run / "wrong.json"),
                                      phase_id="wrong-out", phase="review", event="phase-start",
                                      repo="api")

    def test_phase_from_flags_end_binds_start_sha256(self):
        start = self.run / "telemetry/bound-start.json"
        end = self.run / "telemetry/bound-end.json"
        workflow.phase_from_flags(self.contract, str(start), phase_id="bound", phase="review",
                                  event="phase-start", repo="api", at="2026-10-12T00:00:00Z")
        workflow.phase_from_flags(self.contract, str(end), phase_id="bound", phase="review",
                                  event="phase-end", repo="api", status="passed", end_reason="done",
                                  at="2026-10-12T00:10:00Z")
        self.assertEqual(workflow.sha(str(start)), state.load(end)["start_sha256"])

    def test_digest_empty_run_reports_uninitialized(self):
        result = workflow.digest(self.contract, "api")
        self.assertEqual("ok", result["status"])
        self.assertEqual("uninitialized", result["current_status"])
        self.assertEqual(["initialized"], result["next_transitions"])
        self.assertEqual([], result["remaining_findings"])
        self.assertEqual({"contract": "passed", "history": "passed", "budget": "passed",
                          "findings": "empty", "evidence": "empty"}, result["checks"])
        self.assertIsNone(result["artifacts"]["state"])
        self.assertEqual(0, result["artifacts"]["sealed_count"])

    def test_digest_full_run_revalidates_evidence(self):
        self.ready()
        self.implement()
        self.verify()
        result = workflow.digest(self.contract, "api")
        self.assertEqual("ok", result["status"], result.get("errors"))
        self.assertEqual("verified", result["current_status"])
        self.assertIn("edited-unverified", result["next_transitions"])
        self.assertEqual([], result["remaining_findings"])
        self.assertEqual("passed", result["checks"]["evidence"])
        self.assertEqual("empty", result["checks"]["findings"])
        self.assertTrue(result["artifacts"]["state"])
        self.assertGreater(result["artifacts"]["sealed_count"], 0)

    def test_record_evidence_from_flags_matches_file_mode(self):
        self.ready()
        source = self.capture("flags-source.json")
        log = self.run / "flags.log"
        log.write_text("assert expected output\n")
        out = self.run / "flags-evidence.json"
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence",
                   "--contract", self.contract, "--repo", "api",
                   "--claim-id", "env.runtime", "--claim-assertion", "mount inspected",
                   "--kind", "static", "--producer", "orchestrator", "--status", "passed",
                   "--assertion", "runtime mount inspected",
                   "--environment", "fixture", "--data-scope", "null",
                   "--before-manifest", source, "--after-manifest", source,
                   "--artifact", str(log), "--out", str(out)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        record = state.load(out)
        self.assertEqual("env.runtime", record["criterion_id"])
        self.assertEqual([{"id": "env.runtime", "assertion": "mount inspected"}], record["claims"])
        self.assertIn(str(log), record["artifact_hashes"])



    def test_digest_all_repos_reports_every_repo(self):
        self.add_second_repo()
        result = workflow.digest_all_repos(self.contract)
        self.assertEqual("ok", result["status"])
        self.assertEqual("run-1", result["run_id"])
        self.assertEqual({"api", "web"}, set(result["repos"]))
        self.assertEqual("uninitialized", result["repos"]["api"]["current_status"])
        self.assertEqual({"contract", "history", "budget", "findings", "evidence"},
                         set(result["repos"]["api"]["checks"]))
        self.assertEqual(2, result["summary"]["total_repos"])
        self.assertEqual(2, result["checks"]["repos_ok"])

    def test_digest_all_repos_still_prints_failed_repo(self):
        self.add_second_repo()
        (self.run / "web").mkdir(exist_ok=True)
        (self.run / "web" / "state-1.json").write_text('{"foo": "bar"}')
        result = workflow.digest_all_repos(self.contract)
        self.assertEqual("failed", result["status"])
        self.assertEqual("ok", result["repos"]["api"]["status"])
        self.assertEqual("failed", result["repos"]["web"]["status"])
        self.assertIn("history", result["repos"]["web"]["errors"])
        self.assertEqual(1, result["summary"]["failed_repos"])

    def test_digest_cli_rejects_repo_and_all_repos(self):
        command = ["python3", "-I", "-B", str(SCRIPT), "digest", "--contract", self.contract,
                   "--repo", "api", "--all-repos"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(2, result.returncode)

    def test_digest_cli_single_repo_still_works(self):
        command = ["python3", "-I", "-B", str(SCRIPT), "digest", "--contract", self.contract,
                   "--repo", "api"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("ok", json.loads(result.stdout)["status"])

    def test_digest_does_not_read_excluded_review(self):
        protected = self.repo / "private"
        protected.mkdir()
        review = protected / "review.json"
        review.write_text('{}')
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        event = {"schema_version": 2, "run_id": "run-1", "repo": "api", "status": "needs-fix",
                 "review_path": str(review), "source_manifest": self.initial, "artifact_hashes": {}}
        events = [(1, self.run / "api/state-1.json", event)]
        load = state.load

        def guarded_load(path, *args, **kwargs):
            self.assertNotEqual(review, Path(path), "Excluded review was read")
            return load(path, *args, **kwargs)

        with patch.object(workflow, "contract", return_value=self.c), \
             patch.object(workflow, "history", return_value=events), \
             patch.object(workflow, "bound"), patch.object(workflow, "check_event_seals"), \
             patch.object(state, "load", side_effect=guarded_load):
            result = workflow.digest(self.contract, "api", verbose=True)
        self.assertEqual("failed", result["checks"]["findings"])
        self.assertIn("read_excludes", result["errors"]["findings"])

    def test_digest_does_not_enumerate_excluded_telemetry(self):
        telemetry = self.run / "telemetry"
        telemetry.mkdir()
        (telemetry / "private.json").write_text('{}')
        self.c["inherited_read_policy"] = {"repo_paths": {"prior": str(self.run)},
                                            "read_excludes": {"prior": ["telemetry"]}}
        self.save("contract.json", self.c)
        result = workflow.digest(self.contract, "api", verbose=True)
        self.assertEqual("failed", result["status"])
        self.assertEqual("failed", result["checks"]["telemetry"])
        self.assertIn("read_excludes", result["errors"]["telemetry"])

    def test_record_evidence_batch_writes_all_records(self):
        records = [self.batch_entry("a", "fix.ac-1"), self.batch_entry("b", "gate.tests"),
                   self.batch_entry("c", "early.tests")]
        results, ok = workflow.record_evidence_batch(self.contract, records)
        self.assertTrue(ok)
        self.assertEqual(["ok", "ok", "ok"], [r["status"] for r in results])
        for entry in records:
            self.assertTrue(Path(entry["out"]).is_file())
            self.assertEqual(entry["claim_id"], state.load(entry["out"])["criterion_id"])

    def test_record_evidence_batch_reports_invalid_without_losing_valid(self):
        good_a = self.batch_entry("a", "fix.ac-1")
        bad = {"repo": "unknown", "out": str(self.run / "batch-bad-record.json"),
               "claim_id": "bad", "claim_assertion": "x", "kind": "static", "producer": "orchestrator",
               "status": "passed", "assertion": "x", "environment": "fixture", "data_scope": "null"}
        good_c = self.batch_entry("c", "early.tests")
        results, ok = workflow.record_evidence_batch(self.contract, [good_a, bad, good_c])
        self.assertFalse(ok)
        failed = [r for r in results if r["status"] == "failed"]
        self.assertEqual(1, len(failed))
        self.assertIn("Unknown evidence repo", failed[0]["error"])
        self.assertEqual(bad["out"], failed[0]["path"])
        self.assertTrue(Path(good_a["out"]).is_file())
        self.assertTrue(Path(good_c["out"]).is_file())
        self.assertFalse(Path(bad["out"]).is_file())

    def test_record_evidence_batch_cli_writes_and_returns_error(self):
        good = self.batch_entry("a", "fix.ac-1")
        bad = {"repo": "unknown", "out": str(self.run / "batch-bad-record.json"),
               "claim_id": "bad", "claim_assertion": "x", "kind": "static", "producer": "orchestrator",
               "status": "passed", "assertion": "x", "environment": "fixture", "data_scope": "null"}
        batch = self.run / "batch.json"
        batch.write_text(json.dumps([good, bad]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(["ok", "failed"], [r["status"] for r in json.loads(result.stdout)])
        self.assertTrue(Path(good["out"]).is_file())
        self.assertFalse(Path(bad["out"]).is_file())

    def test_record_evidence_batch_cli_reports_non_object_input_file(self):
        invalid = self.run / "invalid-evidence.json"
        good = self.batch_entry("after-invalid", "fix.ac-1")
        batch = self.run / "invalid-evidence-batch.json"
        invalid.write_text("null")
        batch.write_text(json.dumps([
            {"repo": "api", "out": str(self.run / "invalid-record.json"), "file": str(invalid)}, good
        ]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        results = json.loads(result.stdout)
        self.assertEqual(["failed", "ok"], [row["status"] for row in results])
        self.assertIn("Evidence input must be an object", results[0]["error"])
        self.assertTrue(Path(good["out"]).is_file())

    def test_record_evidence_batch_does_not_read_excluded_input_file(self):
        protected = self.repo / "private"
        protected.mkdir()
        source = protected / "evidence.json"
        source.write_text('{}')
        self.c["inherited_read_policy"] = {"repo_paths": {"prior": str(self.repo)},
                                            "read_excludes": {"prior": ["private"]}}
        self.save("contract.json", self.c)
        entry = {"repo": "api", "out": str(self.run / "excluded-record.json"), "file": str(source)}
        load = state.load

        def guarded_load(path, *args, **kwargs):
            self.assertNotEqual(source, Path(path), "Excluded evidence input was read")
            return load(path, *args, **kwargs)

        with patch.object(state, "load", side_effect=guarded_load):
            results, ok = workflow.record_evidence_batch(self.contract, [entry])
        self.assertFalse(ok)
        self.assertIn("read_excludes", results[0]["error"])
        self.assertFalse(Path(entry["out"]).exists())

    def test_record_evidence_batch_cli_reads_allowed_files_with_exclusions(self):
        (self.repo / "private").mkdir()
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        source = self.evidence("fix.ac-1")
        output = self.run / "allowed-record.json"
        batch = self.run / "allowed-batch.json"
        batch.write_text(json.dumps([{"repo": "api", "out": str(output), "file": source}]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(["ok"], [row["status"] for row in json.loads(result.stdout)])
        self.assertEqual("fix.ac-1", state.load(output)["criterion_id"])

    def test_record_evidence_batch_cli_rejects_excluded_batch_file(self):
        protected = self.repo / "private"
        protected.mkdir()
        batch = protected / "batch.json"
        batch.write_text("not JSON")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertIn("read_excludes", result.stderr)
        self.assertEqual("", result.stdout)

    def test_record_evidence_batch_duplicate_output_reports_failure(self):
        first = self.batch_entry("duplicate-a", "fix.ac-1")
        duplicate = {**self.batch_entry("duplicate-b", "gate.tests"), "out": first["out"]}
        last = self.batch_entry("duplicate-c", "early.tests")
        batch = self.run / "duplicate-batch.json"
        batch.write_text(json.dumps([first, duplicate, last]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(["ok", "failed", "ok"], [row["status"] for row in json.loads(result.stdout)])
        self.assertEqual("fix.ac-1", state.load(first["out"])["criterion_id"])
        self.assertTrue(Path(last["out"]).is_file())

    def test_record_evidence_batch_publication_failure_stops_when_requested(self):
        records = [self.batch_entry("race-a", "fix.ac-1"), self.batch_entry("race-b", "gate.tests")]
        with patch.object(state, "write_once", side_effect=FileExistsError("output appeared")):
            results, ok = workflow.record_evidence_batch(self.contract, records, stop_on_fail=True)
        self.assertFalse(ok)
        self.assertEqual(["failed"], [row["status"] for row in results])
        self.assertFalse(Path(records[1]["out"]).exists())

    def test_record_evidence_batch_duplicate_stops_before_later_records(self):
        first = self.batch_entry("stop-a", "fix.ac-1")
        duplicate = {**self.batch_entry("stop-b", "gate.tests"), "out": first["out"]}
        last = self.batch_entry("stop-c", "early.tests")
        batch = self.run / "stop-batch.json"
        batch.write_text(json.dumps([first, duplicate, last]))
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--batch", str(batch), "--stop-on-fail"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode)
        self.assertEqual(["ok", "failed"], [row["status"] for row in json.loads(result.stdout)])
        self.assertTrue(Path(first["out"]).is_file())
        self.assertFalse(Path(last["out"]).exists())

    def test_record_evidence_batch_continues_after_publication_conflict(self):
        first = self.batch_entry("conflict-a", "fix.ac-1")
        second = self.batch_entry("conflict-b", "gate.tests")
        batch = self.run / "conflict-batch.json"
        batch.write_text(json.dumps([first, second]))
        runner = """
import os, runpy, sys
target = sys.argv.pop(1)
real_link = os.link
def conflicting_link(source, destination, **kwargs):
    if destination == target:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=kwargs['dst_dir_fd'])
        with os.fdopen(fd, 'w') as handle:
            handle.write('existing')
    return real_link(source, destination, **kwargs)
os.link = conflicting_link
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
        command = ["python3", "-I", "-B", "-c", runner, Path(first["out"]).name, str(SCRIPT),
                   "record-evidence", "--contract", self.contract, "--batch", str(batch)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, result.returncode, result.stderr)
        self.assertEqual(["failed", "ok"], [row["status"] for row in json.loads(result.stdout)])
        self.assertEqual("existing", Path(first["out"]).read_text())
        self.assertEqual("gate.tests", state.load(second["out"])["criterion_id"])

    def test_run_local_seals_reject_mutable_documents_outside_run_dir(self):
        value = workflow.contract(self.contract)
        outside = self.root / "stage-status.md"
        outside.write_text("status: implemented\n")
        inside = self.run / "handoff.md"
        inside.write_text("sealed\n")
        workflow.require_run_local(value, self.run, [str(inside), str(self.source)])
        with self.assertRaisesRegex(ValueError, "outside the run directory"):
            workflow.require_run_local(value, self.run, [str(outside)])
        self.c["telemetry_policy"] = {"repair_phase_required": False, "run_local_seals": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))



    def test_slices_group_by_dependencies_and_never_parallelize_overlaps(self):
        items = [self.slice_item("a", ["app/A"]), self.slice_item("b", ["app/B"]),
                 self.slice_item("c", ["app/**"]), self.slice_item("d", ["app/D"], depends_on=["a"])]
        path = self.schedule(items, cross=["fix.ac-1"], max_parallel=3)
        result = workflow.slice_schedule(self.contract, "api", path)
        self.assertEqual(result["groups"], [["a", "b"], ["c"], ["d"]])
        # default concurrency is serial even when every slice allows parallelism
        path = self.schedule(items, cross=["fix.ac-1"])
        self.assertTrue(all(len(g) == 1 for g in workflow.slice_schedule(self.contract, "api", path)["groups"]))

    def test_slice_phase_is_bound_to_approved_schedule(self):
        self.schedule([self.slice_item("a", ["app/A"])])
        self.enable_policy()
        start = self.run / "telemetry/slice-repair-start.json"
        end = self.run / "telemetry/slice-repair-end.json"
        fields = dict(phase_id="slice-repair", phase="review-fix", repo="api", slice_id="a")
        workflow.phase_from_flags(self.contract, str(start), event="phase-start", **fields)
        with self.assertRaisesRegex(ValueError, "Unknown telemetry slice"):
            workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed",
                                      **{**fields, "slice_id": "unknown"})
        workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed", **fields)

    def test_slice_resources_and_parallel_flag_block_batching(self):
        items = [self.slice_item("a", ["app/A"], resources=["scratch-db"]),
                 self.slice_item("b", ["app/B"], resources=["scratch-db"]),
                 self.slice_item("c", ["app/C"], parallel_allowed=False)]
        path = self.schedule(items, cross=["fix.ac-1"], max_parallel=3)
        self.assertEqual(workflow.slice_schedule(self.contract, "api", path)["groups"], [["a"], ["b"], ["c"]])

    def test_slice_schedule_rejects_unsafe_proposals(self):
        one = [self.slice_item("a", ["app/A"])]
        cases = {
            "cycle": ([self.slice_item("a", ["x"], depends_on=["b"]), self.slice_item("b", ["y"], depends_on=["a"])],
                      ["fix.ac-1"], "cycle"),
            "unknown dep": ([self.slice_item("a", ["x"], depends_on=["zzz"])], [], "invalid depends_on"),
            "self dep": ([self.slice_item("a", ["x"], depends_on=["a"])], [], "invalid depends_on"),
            "cross mismatch": ([self.slice_item("a", ["x"]), self.slice_item("b", ["y"])], [], "cross_slice_criteria"),
            "bad criterion": ([self.slice_item("a", ["x"], contributions=[{"criterion_id": "nope", "part": "p"}])],
                              [], "unknown criterion"),
            "absolute scope": ([self.slice_item("a", ["/etc"])], [], ""),
        }
        for name, (items, cross, message) in cases.items():
            with self.subTest(name):
                path = self.schedule(items, cross=cross)
                with self.assertRaisesRegex(ValueError, message):
                    workflow.slice_schedule(self.contract, "api", path)
        path = self.schedule(one)
        self.assertEqual(workflow.slice_schedule(self.contract, "api", path)["groups"], [["a"]])

    def test_slice_schedule_needs_approval_hash_and_full_criterion_coverage(self):
        path = self.schedule([self.slice_item("a", ["app/A"])])
        schedule = state.load(path)
        schedule["approved"] = False
        Path(path).write_text(json.dumps(schedule))
        with self.assertRaisesRegex(ValueError, "not explicitly approved"):
            workflow.slice_schedule(self.contract, "api", path)
        path = self.schedule([self.slice_item("a", ["app/A"])])
        Path(path).write_text(Path(path).read_text() + " ")  # altered after approval
        with self.assertRaisesRegex(ValueError, "declared in the contract with its hash"):
            workflow.slice_schedule(self.contract, "api", path)
        self.c["criteria"].append({**self.c["criteria"][0], "id": "fix.ac-2"})
        path = self.schedule([self.slice_item("a", ["app/A"])])
        with self.assertRaisesRegex(ValueError, "without any slice contribution: fix.ac-2"):
            workflow.slice_schedule(self.contract, "api", path)

    def test_argv_check_is_quoted_once_and_matches_real_exit_status(self):
        argv = ["sh", "-c", "find . -name '*.php' | grep -q nomatch; test $? -ne 0"]
        self.c["pre_review_checks"]["api"][0] = {"id": "early.tests", "kind": "empirical", "argv": argv,
                                                 "verification": "no match"}
        self.save("contract.json", self.c)
        entry = workflow.spec(workflow.contract(self.contract), "api", "early.tests")
        self.assertEqual(workflow.check_command(entry), __import__("shlex").join(argv))
        # The expanded $? must be evaluated by the inner shell, not by an outer wrapper.
        done = subprocess.run(entry["argv"], cwd=self.repo)
        self.assertEqual(done.returncode, 0)
        self.c["pre_review_checks"]["api"][0]["command"] = "x"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "exactly one of command or argv"):
            workflow.contract(self.contract)

    def test_reproduced_bug_requires_initial_failure_and_same_after_scenario(self):
        before = self.evidence("fix.ac-1", status="failed", source=self.initial)
        self.c["acceptance"].update(mode="reproduced-bug", before_evidence={"api": before})
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_code_only_cannot_become_verified(self):
        self.move("initialized")
        pre = self.save("preflight.json", self.artifact(status="blocked", reason="DB unavailable"))
        self.move("preflight-blocked", preflight_path=pre, reason="DB unavailable")
        auth = self.save("authorization.json", self.artifact(user_authorization="User explicitly permits code-only scope"))
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "original scenario",
            "status": "unverified", "reason": "DB unavailable", "evidence_paths": []}]))
        self.source.write_text("code-only")
        self.move("implemented", matrix_path=matrix, code_only_authorization=auth)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        with self.assertRaisesRegex(ValueError, "Code-only"):
            self.move("verified", assessment_path="missing")

    def test_review_deferral_decision_binding_and_eligibility(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Suggestion",
                   "status": "new", "category": "Logic", "description": "additional log",
                   "recommendation": "add log", "failure_scenario": "diagnosis takes longer",
                   "verification_expectation": "inspect log", "criterion_ids": [],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        events = workflow.history(self.run / "api")
        previous_path, previous = events[-1][1:]
        decision = self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer api-1?", user_authorization="Defer api-1", reason="Later task",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=1, finding_id="api-1",
            source_fingerprint=previous["source_fingerprint"])
        final = workflow.manifest(self.c, "api", previous["source_manifest"])
        path = self.save("deferral.json", decision)
        self.assertEqual("api-1", workflow.validate_review_deferral(
            self.contract, self.c, "api", events, path, final)[1]["finding_id"])
        for index, changes in enumerate(({"approved_by": "reviewer"}, {"finding_id": "api-2"},
                                         {"review_sha256": "wrong"}, {"source_fingerprint": "wrong"})):
            invalid = self.save(f"deferral-invalid-{index}.json", {**decision, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                workflow.validate_review_deferral(self.contract, self.c, "api", events, invalid, final)
        result = self.move("reviewed-with-findings", review_deferral_path=path)
        self.assertEqual(["api-1"], result["deferred_finding_ids"])
        self.assertEqual(0, result["review_fix_count"])
        self.assertEqual(1, result["latest_review_round"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaises(ValueError):
            self.move("gates-passed", gate_evidence_paths=[])
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path=self.save("missing-proof.json", self.artifact(
                producer="orchestrator", requirements_match=True, criteria=[])))
        assessment = self.save("deferral-assessment.json", self.artifact(producer="orchestrator",
            requirements_match=True, criteria=[{"criterion_id": "fix.ac-1", "implementation": "met",
            "verification": "verified", "reason": "scenario verified", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        completion = state.load(self.run / "completion.json")["repos"]["api"]
        self.assertEqual("Later task", completion["open_findings"][0]["deferral"]["reason"])
        self.assertTrue(completion["review_deferrals"][0]["active"])

    def test_deferral_mixed_findings_and_stale_source(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        suggestion = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Suggestion",
                      "status": "new", "category": "Logic", "description": "additional log",
                      "recommendation": "add log", "failure_scenario": "diagnosis takes longer",
                      "verification_expectation": "inspect log", "criterion_ids": [], "verification_kind": "static"}
        warning = {**suggestion, "id": "api-2", "severity": "Warning", "criterion_ids": ["fix.ac-1"]}
        review_path = self.review([suggestion, warning])
        self.move("needs-fix", review_path=review_path)
        events = workflow.history(self.run / "api")
        previous_path, previous = events[-1][1:]
        decision = self.artifact(workflow="fix", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer api-1?", user_authorization="Defer api-1", reason="Later task",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=1, finding_id="api-1",
            source_fingerprint=previous["source_fingerprint"])
        path = self.save("mixed-deferral.json", decision)
        with self.assertRaisesRegex(ValueError, "status"):
            self.move("reviewed-with-findings", review_deferral_path=path)
        original = self.source.read_text()
        self.source.write_text("changed after review")
        with self.assertRaisesRegex(ValueError, "source changed|Deferral source"):
            self.move("needs-fix", review_deferral_path=path)
        self.source.write_text(original)
        result = self.move("needs-fix", review_deferral_path=path)
        self.assertEqual(["api-1"], result["deferred_finding_ids"])
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(["api-1", "api-2"], budget["open_finding_ids"])
        self.assertEqual(["api-2"], budget["repair_finding_ids"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.source.write_text("repair changed source\n")
        applied = self.save("mixed-applied.json", self.artifact(round=1, applied=[],
            failed=[{"id": "api-2", "reason": "still needs work"}],
            skipped=[{"id": "api-1", "reason": "Later task"}]))
        repaired = self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.assertNotIn("deferred_finding_ids", repaired)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        next_review = self.review([{**suggestion, "status": "recurring"}, {**warning, "status": "recurring"}])
        self.move("needs-fix", review_path=next_review)
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(["api-1", "api-2"], budget["open_finding_ids"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_deferral_rejects_suggestion_linked_to_mandatory_criterion(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Suggestion",
                   "status": "new", "category": "Logic", "description": "missing behavior",
                   "recommendation": "complete behavior", "failure_scenario": "original scenario fails",
                   "verification_expectation": "test scenario", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        path = self.save("mandatory-deferral.json", self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer?", user_authorization="Defer", reason="Later",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=1, finding_id="api-1",
            source_fingerprint=previous["source_fingerprint"]))
        with self.assertRaisesRegex(ValueError, "mandatory"):
            self.move("reviewed-with-findings", review_deferral_path=path)

    def test_user_budget_grants_reject_premature_and_invalid_requests(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)

        def grant(name, previous_path, additional=1):
            grant_path = self.run / "budget-grants" / f"{name}.json"
            grant_path.parent.mkdir(parents=True, exist_ok=True)
            grant_path.write_text(json.dumps(self.artifact(
                workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=additional,
                purpose="review-fix", reason=f"Continue {name}", approved_by="user",
                user_authorization=f"Grant {additional} pass", approval_question=f"Grant {additional}?",
                approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
                previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
                review_sha256=workflow.sha(review_path), review_round=1, finding_ids=["api-1"], criterion_ids=[])))
            return str(grant_path)

        first_previous = workflow.history(self.run / "api")[-1][1]
        first_grant = grant("one", first_previous)
        with self.assertRaisesRegex(ValueError, "not exhausted"):
            self.move("needs-fix", budget_grant_path=first_grant)
        for index, invalid_count in enumerate((0, -1, 1.5, True)):
            invalid_grant = grant(f"invalid-{index}", first_previous, invalid_count)
            with self.subTest(additional_passes=invalid_count), self.assertRaisesRegex(
                    ValueError, "positive integer"):
                self.move("needs-fix", budget_grant_path=invalid_grant)
        with self.assertRaisesRegex(ValueError, "Request overrides"):
            self.move("needs-fix", budget_grant_path=first_grant, review_fix_limit=99)
        self.assertEqual(3, workflow.review_budget(
            workflow.history(self.run / "api"), self.contract, self.c, "api")[0])

    def test_review_fix_next_decisions_are_read_only(self):
        self.enable_policy()
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous = workflow.history(self.run / "api")[-1][2]
        manifest = self.capture("repair-capsule-manifest.json")
        capsule = self.save("repair-capsule.json", self.artifact(written_by="original-1",
                            source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        def snapshot():
            return {str(path): path.read_bytes() if path.is_file() else None
                    for root in (self.run, self.repo) for path in root.rglob("*")}

        before = snapshot()
        ready = workflow.review_fix_next(self.contract, "api", capsule)
        self.assertEqual(("ready", "spawn", "implementer"), (ready["status"], ready["action"], ready["role"]), ready)
        command = ["python3", "-I", "-B", str(SCRIPT), "review-fix-next", "--contract", self.contract,
                   "--repo", "api"]
        cli = subprocess.run([*command, "--capsule-path", capsule], capture_output=True, text=True)
        self.assertEqual(0, cli.returncode, cli.stderr)
        self.assertEqual(ready, json.loads(cli.stdout))
        blocked = workflow.review_fix_next(self.contract, "api")
        self.assertEqual("capsule-required", blocked["blocker"]["code"])
        cli = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(1, cli.returncode, cli.stderr)
        self.assertEqual(blocked, json.loads(cli.stdout))
        self.assertEqual(ready, workflow.review_fix_next(self.contract, "api", capsule))
        self.assertEqual(before, snapshot())
        bad = self.save("bad-capsule.json", self.artifact(written_by="other",
                        source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        self.assertIn("current author", workflow.review_fix_next(self.contract, "api", bad)["blocker"]["message"])
        stale = self.save("stale-capsule.json", self.artifact(written_by="original-1",
                          source_fingerprint="stale", manifest_path=manifest))
        self.assertIn("stale", workflow.review_fix_next(self.contract, "api", stale)["blocker"]["message"])
        missing = self.save("missing-manifest-capsule.json", self.artifact(
            written_by="original-1", source_fingerprint=previous["source_fingerprint"],
            manifest_path=str(self.run / "missing-manifest.json")))
        self.assertIn("missing-manifest.json", workflow.review_fix_next(self.contract, "api", missing)["blocker"]["message"])
        Path(self.scope).write_text(json.dumps(["different.txt"]))
        self.assertIn("Stale scope_path", workflow.review_fix_next(self.contract, "api", capsule)["blocker"]["message"])
        Path(self.scope).write_text(json.dumps(["source.txt"]))
        self.source.write_text("drift")
        self.assertEqual("blocked", workflow.review_fix_next(self.contract, "api", capsule)["status"])

    def test_review_fix_next_resumes_current_author(self):
        self.enable_policy()
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        result = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("ready", "resume", "original-1"),
                         (result["status"], result["action"], result["inputs"]["current_author_agent_id"]))
        self.repair_pair("pending-review", action="review-fix", close=False)
        blocked = workflow.review_fix_next(self.contract, "api")
        self.assertIsNone(blocked["action"])
        self.assertIn("phase is still open", blocked["blocker"]["message"])


    def test_repo_partial_review_fix_resume(self):
        self.exercise_repo_partial_review_fix()

    def test_repo_partial_review_fix_capsule_handoff(self):
        self.exercise_repo_partial_review_fix(rotation=True)

    def test_repo_partial_review_fix_rejects_exhausted_budget(self):
        self.exercise_repo_partial_review_fix(exhausted=True)

    def test_repo_partial_review_fix_retains_failed_retry_reservation(self):
        self.exercise_repo_partial_review_fix(failed_retry=True)

    def test_repo_partial_review_fix_inspects_repeated_retry(self):
        self.exercise_repo_partial_review_fix(failed_retry=True, repeated_retry=True)

    def test_repo_partial_review_fix_failed_retry_capsule_author(self):
        self.exercise_repo_partial_review_fix(rotation=True, failed_retry=True)

    def test_repo_partial_review_fix_repeated_retry_static_proof(self):
        self.exercise_repo_partial_review_fix(failed_retry=True, repeated_retry=True, static_retry=True)

    def test_repo_partial_review_fix_competing_continuations(self):
        self.exercise_repo_partial_review_fix(failed_retry=True, race_retry=True)

    def test_retry_dependency_observations_reject_source_and_state_drift(self):
        dependency = self.root / "dependency"
        dependency.mkdir()
        dependency_source = dependency / "source.txt"
        dependency_source.write_text("version one")
        self.c["repos"].append("web")
        self.c["repo_paths"]["web"] = str(dependency)
        self.c["criteria"][0]["repos"].append("web")
        self.save("contract.json", self.c)
        findings = self.save("dependency-findings.json", self.artifact(
            findings=[{"id": "api-1", "criterion_ids": ["fix.ac-1"]}]))
        api_source = state.checked_manifest(self.initial)
        api_event = self.artifact(status="blocked", review_path=findings, scope=["source.txt"],
                                  source_scope=[], excludes=[], source_manifest=self.initial,
                                  source_fingerprint=api_source["fingerprint"])
        self.save("api/state-1.json", api_event)
        dependency_manifest = self.save("dependency-source.json", state.capture(dependency, ["source.txt"]))
        dependency_event = self.artifact(repo="web", status="initialized", at="2026-01-02T00:00:00Z", scope=["source.txt"],
                                         source_scope=[], excludes=[], source_manifest=dependency_manifest,
                                         source_fingerprint=state.checked_manifest(dependency_manifest)["fingerprint"])
        dependency_state = self.save("web/state-1.json", dependency_event)
        audit = {"state_sha256": workflow.sha(dependency_state)}
        with patch.object(workflow, "validate_history", return_value=audit):
            snapshots = workflow.repo_retry_dependency_snapshots(self.contract, self.c, "api", ["api-1"])
        self.assertEqual({"api", "web"}, set(snapshots))
        with self.assertRaisesRegex(ValueError, "advanced after"):
            workflow.validate_retry_predecessor_dependencies(
                self.contract, self.c, "api", {"at": "2026-01-01T00:00:00Z"}, snapshots)
        workflow.validate_retry_predecessor_dependencies(
            self.contract, self.c, "api", {"at": "2026-01-03T00:00:00Z"}, snapshots)
        dependency_source.write_text("version two")
        with patch.object(workflow, "validate_history", return_value=audit):
            with self.assertRaisesRegex(ValueError, "dependency source differs"):
                workflow.repo_retry_dependency_snapshots(self.contract, self.c, "api", ["api-1"])
        dependency_source.write_text("version one")
        self.save("web/state-2.json", dependency_event)
        with self.assertRaisesRegex(ValueError, "state is stale"):
            workflow.validate_retry_dependencies(self.contract, self.c, "api", api_event, ["api-1"], snapshots,
                                                 datetime.now(timezone.utc).isoformat(), historical=False)
        workflow.validate_retry_dependencies(self.contract, self.c, "api", api_event, ["api-1"], snapshots,
                                             datetime.now(timezone.utc).isoformat(), historical=True)
        writer_start = self.save("telemetry/dependency-writer-start.json", {
            "repo": "web", "phase": "review-fix", "event": "phase-start", "at": "2026-01-04T00:00:00Z"})
        writer_end = self.save("telemetry/dependency-writer-end.json", {
            "repo": "web", "phase": "review-fix", "event": "phase-end", "status": "blocked",
            "at": "2026-01-04T00:01:00Z", "start_sha256": workflow.sha(writer_start)})
        with self.assertRaisesRegex(ValueError, "writer overlaps"):
            workflow.require_no_retry_dependency_writers(self.contract, self.c, "api", snapshots,
                "2026-01-03T00:00:00Z", "2026-01-05T00:00:00Z")
        with self.assertRaisesRegex(ValueError, "writer overlaps"):
            workflow.validate_retry_predecessor_dependencies(
                self.contract, self.c, "api", {"at": "2026-01-03T00:00:00Z"}, snapshots,
                through="2026-01-05T00:00:00Z")
        workflow.require_no_retry_dependency_writers(self.contract, self.c, "api", snapshots,
            "2026-01-05T00:00:00Z", "2026-01-06T00:00:00Z")
        Path(writer_end).unlink()
        with self.assertRaisesRegex(ValueError, "writer overlaps"):
            workflow.require_no_retry_dependency_writers(self.contract, self.c, "api", snapshots,
                "2026-01-03T00:00:00Z", "2026-01-05T00:00:00Z")

    def test_repo_partial_review_fix_allows_verification_without_more_edits(self):
        self.exercise_repo_partial_review_fix(evidence_only=True)

    def test_repo_partial_review_fix_rejects_unbound_finding_proof(self):
        self.exercise_repo_partial_review_fix(evidence_only=True, unbound_evidence=True)

    def test_review_fix_next_after_grant(self):
        from datetime import datetime, timezone
        self.enable_policy()
        self.ready()
        self.implement()
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            phase = self.repair_pair(f"grant-gap-{number}", action="plan-gap")
            self.move("edited-unverified", action="plan-gap", repair_phase_id=phase)
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review = self.review([finding])
        self.move("needs-fix", review_path=review)
        self.assertEqual("record-capped", workflow.review_fix_next(self.contract, "api")["action"])
        self.move("capped", reason="review-fix budget exhausted")
        previous = workflow.history(self.run / "api")[-1]
        self.assertEqual("request-budget-decision", workflow.review_fix_next(self.contract, "api")["action"])
        grant = self.save("budget-grants/next.json", self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="Resolve finding", approved_by="user",
            user_authorization="Grant one pass", approval_question="Grant one pass?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=4, finding_ids=["api-1"], criterion_ids=[]))
        self.move("needs-fix", budget_grant_path=grant)
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("ready", "resume", 1),
                         (decision["status"], decision["action"], decision["budget"]["remaining_passes"]), decision)

    def test_review_budget_precheck_is_read_only_and_reports_open_findings(self):
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        latest_review = self.review([finding])
        self.move("needs-fix", review_path=latest_review)
        states_before = [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))]
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((3, 3, 0, True), (status["limit"], status["used_passes"],
                                           status["remaining_passes"], status["exhausted"]))
        self.assertEqual(["api-1"], status["open_finding_ids"])
        self.assertEqual([finding], status["open_findings"])
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("blocked", "record-capped", "budget-exhausted"),
                         (decision["status"], decision["action"], decision["blocker"]["code"]))
        Path(self.scope).write_text(json.dumps(["different.txt"]))
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertIsNone(decision["action"])
        self.assertIn("Stale scope_path", decision["blocker"]["message"])
        Path(self.scope).write_text(json.dumps(["source.txt"]))
        self.assertEqual({"Critical": 0, "Warning": 1, "Suggestion": 0}, status["findings_by_severity"])
        self.assertTrue(status["source_matches_state"])
        with self.assertRaisesRegex(ValueError, "Review-fix budget exhausted"):
            self.move("edited-unverified", action="review-fix")
        self.assertEqual(states_before,
                         [path.read_bytes() for path in sorted((self.run / "api").glob("state-*.json"))])
        self.move("capped", reason="review-fix budget exhausted")
        capped = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(("capped", ["api-1"]),
                         (capped["latest_status"], capped["open_finding_ids"]))
        decision = workflow.review_fix_next(self.contract, "api")
        self.assertEqual(("blocked", "request-budget-decision"), (decision["status"], decision["action"]))
        from datetime import datetime, timezone
        previous = workflow.history(self.run / "api")[-1]
        decision = self.artifact(workflow="fix", approved_by="user", approval_question="Accept findings?",
                                 user_authorization="Accept", approved_at=datetime.now(timezone.utc).isoformat(),
                                 contract_sha256=workflow.sha(self.contract), previous_state_path=str(previous[1]),
                                 previous_state_sha256=workflow.sha(previous[1]), review_path=latest_review,
                                 review_sha256=workflow.sha(latest_review), review_round=4,
                                 finding_ids=["api-1"], source_fingerprint=previous[2]["source_fingerprint"])
        invalid = self.save("invalid-acceptance.json", {**decision, "finding_ids": []})
        with self.assertRaisesRegex(ValueError, "finding scope"):
            self.move("reviewed-with-findings", review_acceptance_path=invalid)
        for index, changes in enumerate(({"approved_by": "reviewer"}, {"previous_state_sha256": "bad"},
                                         {"review_sha256": "bad"}, {"repo": "other"})):
            invalid = self.save(f"invalid-acceptance-{index}.json", {**decision, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.move("reviewed-with-findings", review_acceptance_path=invalid)
        accepted = self.save("acceptance.json", decision)
        original_source = self.source.read_text()
        self.source.write_text("unapproved change")
        with self.assertRaisesRegex(ValueError, "source changed"):
            self.move("reviewed-with-findings", review_acceptance_path=accepted)
        self.source.write_text(original_source)
        result = self.move("reviewed-with-findings", review_acceptance_path=accepted)
        self.assertEqual(accepted, result["review_acceptance_path"])
        self.assertEqual(4, result["latest_review_round"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        failed_gate = self.evidence("gate.tests", status="failed")
        with self.assertRaisesRegex(ValueError, "did not pass"):
            self.move("gates-passed", gate_evidence_paths=[failed_gate])
        with self.assertRaisesRegex(ValueError, "Repo not verified"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        failed_assessment = self.save("failed-assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "partial", "verification": "unverified",
                       "reason": "original scenario remains unverified", "evidence_paths": []}]))
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path=failed_assessment)
        with self.assertRaisesRegex(ValueError, "Repo not verified"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        assessment = self.save("accepted-assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario verified", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        recorded = state.load(self.run / "completion.json")["repos"]["api"]["open_findings"]
        self.assertEqual(["api-1"], [item["id"] for item in recorded])
        self.assertEqual(accepted, recorded[0]["review_acceptance_path"])

    def test_review_fix_grant_binds_unchanged_source_and_precedes_repair(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        previous = workflow.history(self.run / "api")[-1][1]
        grant_path = self.run / "budget-grants/review-fix.json"
        grant_path.parent.mkdir(parents=True, exist_ok=True)
        grant_path.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=2,
            purpose="review-fix", reason="Resolve remaining finding", approved_by="user",
            user_authorization="Grant two additional review-fix passes", approval_question="Grant +2 or stop?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous),
            previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=workflow.history(self.run / "api")[-1][2]["latest_review_round"],
            finding_ids=["api-1"], criterion_ids=[])))
        self.source.write_text("unauthorized edit before grant\n")
        self.assertFalse(workflow.review_budget_status(self.contract, "api")["source_matches_state"])
        with self.assertRaisesRegex(ValueError, "Grant cannot accompany source edits"):
            self.move("needs-fix", budget_grant_path=str(grant_path))
        self.source.write_text("plan-gap-2\n")
        approved = self.move("needs-fix", budget_grant_path=str(grant_path))
        self.assertTrue(approved["budget_grant_applied"])
        self.assertEqual((3, 5), (approved["review_fix_count"], approved["review_fix_limit"]))
        self.assertEqual("needs-fix", approved["status"])
        self.source.write_text("approved review repair\n")
        proof_path = self.evidence("fix.ac-1", kind="static")
        proof_record = state.load(proof_path)
        proof_record["claims"] = [{"id": "api-1", "assertion": "finding is resolved"}]
        Path(proof_path).write_text(json.dumps(proof_record))
        applied_path = self.save("review-fix-applied.json", self.artifact(
            round=approved["latest_review_round"], applied=[{"id": "api-1", "verified": "output checked",
            "verification_kind": "static", "evidence_paths": [proof_path]}], failed=[], skipped=[]))
        repaired = self.move("edited-unverified", action="review-fix", applied_path=applied_path)
        self.assertEqual((4, 5), (repaired["review_fix_count"], repaired["review_fix_limit"]))

    def test_extra_review_pass_then_accept_remaining_findings(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        for number in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"plan-gap-{number}\n")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review = self.review([finding])
        self.move("needs-fix", review_path=review)
        self.move("capped", reason="budget exhausted")
        previous = workflow.history(self.run / "api")[-1]
        grant = self.save("budget-grants/extra.json", self.artifact(
            workflow=self.c["workflow"], contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="One more attempt", approved_by="user",
            user_authorization="Grant one pass", approval_question="Grant one pass?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=4, finding_ids=["api-1"], criterion_ids=[]))
        granted = self.move("needs-fix", budget_grant_path=grant)
        self.assertEqual((3, 4), (granted["review_fix_count"], granted["review_fix_limit"]))
        applied = self.save("extra-applied.json", self.artifact(round=4, applied=[],
            failed=[{"id": "api-1", "reason": "Repair did not resolve the finding"}], skipped=[]))
        self.source.write_text("attempted review repair\n")
        self.move("edited-unverified", action="review-fix", applied_path=applied)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        new_finding = {**finding, "id": "api-2", "severity": "Critical", "status": "new",
                       "description": "second issue", "failure_scenario": "another input fails"}
        review = self.review([{**finding, "status": "recurring"}, new_finding])
        self.move("needs-fix", review_path=review)
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((4, 4, True), (budget["used_passes"], budget["limit"], budget["exhausted"]))
        self.assertEqual({"Critical": 1, "Warning": 1, "Suggestion": 0}, budget["findings_by_severity"])
        self.move("capped", reason="additional pass exhausted")
        previous = workflow.history(self.run / "api")[-1]
        decision = self.save("extra-acceptance.json", self.artifact(
            workflow=self.c["workflow"], approved_by="user", approval_question="Accept remaining finding?",
            user_authorization="Accept", approved_at=datetime.now(timezone.utc).isoformat(),
            contract_sha256=workflow.sha(self.contract), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=5, finding_ids=["api-1", "api-2"],
            source_fingerprint=previous[2]["source_fingerprint"]))
        accepted = self.move("reviewed-with-findings", review_acceptance_path=decision)
        self.assertEqual((4, 4, 5), (accepted["review_fix_count"], accepted["review_fix_limit"],
                                     accepted["latest_review_round"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("extra-assessment.json", self.artifact(producer="checker", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario verified", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        repo = state.load(self.run / "completion.json")["repos"]["api"]
        self.assertEqual((1, 4, 4), (repo["review_budget"]["granted_additional_passes"],
                                    repo["review_budget"]["used_passes"], repo["review_budget"]["effective_limit"]))
        self.assertEqual([("api-1", decision), ("api-2", decision)], [
            (item["id"], item["review_acceptance_path"]) for item in repo["open_findings"]])

    def test_ship_extra_review_pass_then_accept_remaining_findings(self):
        plan = self.root / "plan.md"
        plan.write_text("approved requirement")
        snapshot = self.run / "approved-plan.md"
        snapshot.write_bytes(plan.read_bytes())
        self.c.update(workflow="ship", plan_path=str(plan), approved_snapshot=str(snapshot),
                      plan_sha256=workflow.sha(plan))
        self.save("contract.json", self.c)
        self.test_extra_review_pass_then_accept_remaining_findings()

    def test_budget_grant_carries_validated_usage_from_prior_runs(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "null returns wrong result",
                   "verification_expectation": "assert null output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        review_path = self.review([finding])
        self.move("needs-fix", review_path=review_path)
        previous = workflow.history(self.run / "api")[-1][1]
        prior_sources = []
        original = self.run, self.scope, self.initial, self.base, self.c, self.contract, self.counter
        original_source = self.source.read_text()
        for run_id, used in (("older-run", 1), ("other-run", 2)):
            self.new_budget_run(run_id)
            self.ready()
            self.implement()
            self.record_gate_fix()
            for number in range(used):
                self.move("reviewed", review_path=self.review())
                self.source.write_text(f"repair acceptance gap {number}")
                self.move("edited-unverified", action="plan-gap")
                self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
            audited = workflow.validate_history(self.contract, "api")
            prior_sources.append({"run_id": run_id, "contract_path": self.contract,
                                  "contract_sha256": workflow.sha(self.contract), "state_path": audited["state_path"],
                                  "state_sha256": audited["state_sha256"], "used_passes": used, "effective_limit": 3})
        self.run, self.scope, self.initial, self.base, self.c, self.contract, self.counter = original
        self.source.write_text(original_source)
        grant_path = self.run / "budget-grants" / "carryover.json"
        grant_path.parent.mkdir(parents=True, exist_ok=True)
        grant_path.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="Carry historical review usage forward",
            approved_by="user", user_authorization="Grant one additional pass",
            approval_question="Grant one pass?", approved_at=datetime.now(timezone.utc).isoformat(),
            previous_state_path=str(previous), previous_state_sha256=workflow.sha(previous),
            review_path=review_path, review_sha256=workflow.sha(review_path), review_round=1,
            finding_ids=["api-1"], criterion_ids=[], historical_used_passes=3,
            historical_budget_sources=prior_sources)))
        approved = self.move("needs-fix", budget_grant_path=str(grant_path))
        self.assertEqual((0, 1), (approved["review_fix_count"], approved["review_fix_limit"]))
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((1, 3, 1, True), (status["limit"], status["historical_used_passes"],
                                           status["remaining_passes"], status["source_matches_state"]))
        self.assertEqual(3, workflow.review_budget(
            workflow.history(self.run / "api"), self.contract, self.c, "api")[1][0]["historical_used_passes"])
        self.source.write_text("first authorized repair\n")
        proof_path = self.evidence("fix.ac-1", kind="static")
        proof_record = state.load(proof_path)
        proof_record["claims"] = [{"id": "api-1", "assertion": "finding repair checked"}]
        Path(proof_path).write_text(json.dumps(proof_record))
        applied_path = self.save("carryover-applied.json", self.artifact(
            round=1, applied=[{"id": "api-1", "verified": "source inspected",
            "verification_kind": "static", "evidence_paths": [proof_path]}], failed=[], skipped=[]))
        self.move("edited-unverified", action="review-fix", applied_path=applied_path)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        next_review = self.review([{**finding, "status": "recurring"}])
        self.move("needs-fix", review_path=next_review)
        next_previous = workflow.history(self.run / "api")[-1][1]
        next_grant = self.run / "budget-grants" / "carryover-second.json"
        next_grant.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="review-fix", reason="One more bounded repair after carryover is consumed",
            approved_by="user", user_authorization="Grant one further pass",
            approval_question="Grant one further pass?", approved_at=datetime.now(timezone.utc).isoformat(),
            previous_state_path=str(next_previous), previous_state_sha256=workflow.sha(next_previous),
            review_path=next_review, review_sha256=workflow.sha(next_review), review_round=2,
            finding_ids=["api-1"], criterion_ids=[], historical_used_passes=3,
            historical_budget_sources=prior_sources)))
        second = self.move("needs-fix", budget_grant_path=str(next_grant))
        second_status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(2, second_status["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual((1, 2), (second["review_fix_count"], second["review_fix_limit"]))
        self.assertEqual((2, 1, 4), (second_status["limit"], second_status["remaining_passes"],
                                   second_status["cumulative_used_passes"]))

    def test_historical_budget_source_rejects_changed_state_hash(self):
        hist = self.run / "historical" / "run-a"
        hist.mkdir(parents=True)
        contract_path = hist / "contract.json"
        contract_path.write_text(json.dumps({"workflow": "fix", "run_id": "run-a", "repos": ["api"]}))
        state_path = hist / "api" / "state-1.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text("{}")
        source = {"run_id": "run-a", "contract_path": str(contract_path),
                  "contract_sha256": workflow.sha(contract_path), "state_path": str(state_path),
                  "state_sha256": workflow.sha(state_path), "used_passes": 1, "effective_limit": 3}
        state_path.write_text("{\"changed\":true}")
        with patch.object(workflow, "validate_history", return_value={
                "run_id": "run-a", "state_path": str(state_path), "review_fix_count": 1,
                "review_fix_limit": 3}):
            with self.assertRaisesRegex(ValueError, "Historical budget state hash/path mismatch"):
                workflow.historical_budget_sources([source], "api", "fix", self.contract)

    def test_historical_history_rejects_forged_counters_and_cycles(self):
        api_dir = self.run / "api"
        api_dir.mkdir(parents=True, exist_ok=True)
        forged = {"run_id": "run-1", "repo": "api", "sequence": 1,
                  "status": "initialized", "review_fix_count": 3, "gate_fix_count": 0,
                  "latest_review_round": 0, "review_fix_limit": 3, "artifact_hashes": {}}
        (api_dir / "state-1.json").write_text(json.dumps(forged))
        with self.assertRaisesRegex(ValueError, "not derived from repair events"):
            workflow.validate_history(self.contract, "api")
        (api_dir / "state-1.json").unlink()
        with self.assertRaisesRegex(ValueError, "reference cycle/current-run ancestry"):
            workflow.validate_history(self.contract, "api", {Path(self.contract).resolve()})

    def test_plan_gap_repair_uses_user_extended_repo_budget(self):
        from datetime import datetime, timezone
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        for number in range(1, 4):
            self.source.write_text(f"plan-gap-{number}\n")
            event = self.move("edited-unverified", action="plan-gap")
            self.assertEqual(number, event["review_fix_count"])
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
            self.move("reviewed", review_path=self.review())
        self.move("capped", reason="standard review-fix budget exhausted")
        previous = workflow.history(self.run / "api")[-1][1]
        review_path = workflow.history(self.run / "api")[-1][2]["review_path"]
        grant_path = self.run / "budget-grants" / "plan-gap.json"
        grant_path.parent.mkdir(parents=True, exist_ok=True)
        grant_path.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="plan-gap", reason="Close remaining acceptance gap", approved_by="user",
            user_authorization="Grant one additional pass", approval_question="Grant +1 or stop?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous),
            previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=4, finding_ids=[],
            criterion_ids=["fix.ac-1"])))
        approved = self.move("reviewed", budget_grant_path=str(grant_path))
        self.assertEqual(4, approved["review_fix_limit"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        original_grant = grant_path.read_bytes()
        grant_path.write_text(original_grant.decode() + " ")
        with self.assertRaisesRegex(ValueError, "grant seal mismatch"):
            workflow.review_budget(workflow.history(self.run / "api"), self.contract, self.c, "api")
        grant_path.write_bytes(original_grant)
        self.source.write_text("plan-gap-4\n")
        fourth = self.move("edited-unverified", action="plan-gap")
        self.assertEqual(4, fourth["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        previous = workflow.history(self.run / "api")[-1][1]
        review_path = workflow.history(self.run / "api")[-1][2]["review_path"]
        second_grant = self.run / "budget-grants" / "plan-gap-second.json"
        second_grant.write_text(json.dumps(self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1,
            purpose="plan-gap", reason="One more independently reviewed acceptance repair", approved_by="user",
            user_authorization="Grant one additional pass again", approval_question="Grant another +1?",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous),
            previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=5, finding_ids=[],
            criterion_ids=["fix.ac-1"])))
        approved_again = self.move("reviewed", budget_grant_path=str(second_grant))
        self.assertEqual(5, approved_again["review_fix_limit"])
        with self.assertRaisesRegex(ValueError, "bound to another state"):
            self.move("reviewed", budget_grant_path=str(grant_path))
        self.source.write_text("plan-gap-5\n")
        fifth = self.move("edited-unverified", action="plan-gap")
        self.assertEqual(5, fifth["review_fix_count"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        accepted_source = self.source.read_text()
        self.source.write_text("plan-gap-6\n")
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="plan-gap")
        self.source.write_text(accepted_source)
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("grant-assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True, criteria=[{
                "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "the acceptance assertion passed", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        budget = state.load(self.run / "completion.json")["repos"]["api"]["review_budget"]
        self.assertEqual((5, 5, 2, 2), (budget["effective_limit"], budget["used_passes"],
                                       budget["granted_additional_passes"], budget["extra_passes_used"]))
        self.assertEqual(["Close remaining acceptance gap",
                          "One more independently reviewed acceptance repair"],
                         [grant["reason"] for grant in budget["grants"]])

    def test_gate_fix_budget_never_resets_after_review(self):
        self.ready()
        self.implement()
        for number in (1, 2):
            self.move("reviewed", review_path=self.review())
            failed = self.evidence("gate.tests", status="failed")
            self.source.write_text(f"gate fix {number}")
            event = self.move("edited-unverified", action="gate-fix", gate_failure_path=failed, gate_fix_count=0)
            self.assertEqual(number, event["gate_fix_count"])
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        failed = self.evidence("gate.tests", status="failed")
        self.source.write_text("third fix")
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="gate-fix", gate_failure_path=failed)



    def test_gate_fix_audits_aliased_failure_proof_paths(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        proof_path = Path(self.evidence("gate.tests", status="failed"))
        failure_path = f"{proof_path.parent}/./{proof_path.name}"
        proof = state.load(proof_path)
        log_path = Path(proof["artifact_paths"][0])
        aliased_log = f"{log_path.parent}/./{log_path.name}"
        proof["artifact_paths"] = [aliased_log]
        proof["artifact_hashes"][aliased_log] = proof["artifact_hashes"].pop(str(log_path))
        proof_path.write_text(json.dumps(proof))
        self.source.write_text("gate repair with an aliased proof path")
        result = self.move("edited-unverified", action="gate-fix", gate_failure_path=failure_path)
        self.assertEqual(1, result["gate_fix_count"])
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["gate_fix_budget"]["current_used_attempts"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

    def test_gate_fix_successor_accepts_absolute_alias_to_latest_source(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.new_budget_run("successor", predecessor=self.contract)
        item = self.c["budget_continuity"][0]
        alias = self.run / "predecessor-state.json"
        alias.symlink_to(item["source_state_path"])
        item["source_state_path"] = str(alias)
        self.save("contract.json", self.c)
        self.ready()
        self.assert_gate_budget(1, 0)



    def test_gate_fix_legacy_grant_covers_discovered_predecessor(self):
        self.ready()
        self.new_budget_run("prior", predecessor=self.contract)
        source = self.record_budget_source()
        plans = self.root / "plans" / ".fix-runs"
        self.new_budget_run("continued", run_group=plans)
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.apply_historical_plan_gap_grant(source)
        # Discovery gains the predecessor after the grant has already sealed the reference.
        (plans / source["run_id"]).symlink_to(Path(source["contract_path"]).parent, target_is_directory=True)
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(3, status["historical_used_passes"])
        self.assertEqual(1, status["gate_fix_budget"]["historical_used_attempts"])
        self.source.write_text("the already-approved review repair")
        self.assertEqual(1, self.move("edited-unverified", action="plan-gap")["review_fix_count"])

    def test_gate_fix_rejects_transitive_source_for_different_work_item(self):
        self.c["budget_work_items"] = {"api": "different-work"}
        self.save("contract.json", self.c)
        source = self.record_budget_source()
        self.new_budget_run("unlabeled")
        self.c.pop("budget_work_items")
        self.save("contract.json", self.c)
        self.apply_historical_plan_gap_grant(source)
        self.new_budget_run("successor", predecessor=self.contract)
        with self.assertRaisesRegex(ValueError, "Gate-fix source work item mismatch"):
            self.move("initialized")




    def test_gate_fix_successor_budget_spans_three_generations(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.new_budget_run("successor", predecessor=self.contract)
        with self.assertRaisesRegex(ValueError, "overrides certified lifecycle fields"):
            self.move("initialized", gate_fix_budget={"remaining_attempts": 2})
        self.ready()
        self.implement()
        self.assert_gate_budget(1, 0)
        self.assertEqual(1, self.record_gate_fix()["gate_fix_count"])
        self.assert_gate_budget(1, 1)
        self.assert_gate_fix_exhausted()
        self.new_budget_run("next-successor", predecessor=self.contract)
        self.ready()
        self.implement()
        self.assert_gate_budget(2, 0)
        self.assert_gate_fix_exhausted()
        for command in ("validate-history", "review-budget", "digest"):
            with self.subTest(command=command):
                result = subprocess.run(
                    ["python3", "-I", "-B", str(SCRIPT), command, "--contract", self.contract, "--repo", "api"],
                    check=True, capture_output=True, text=True)
                payload = result.stdout.removesuffix(f"OK: {command}\n")
                self.assertEqual(2, json.loads(payload)["gate_fix_budget"]["historical_used_attempts"])

    def test_gate_fix_exhausted_legacy_predecessor_and_certificate(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.record_gate_fix()
        self.move("reviewed", review_path=self.review())
        self.verify_budget_run()
        predecessor = self.contract
        legacy = workflow.history(self.run / "api")
        state_paths = {str(path) for _, path, _ in legacy}
        for _, path, event in legacy:
            event.pop("gate_fix_budget")
            event.pop("gate_fix_sources_sha256")
            event["artifact_hashes"] = {k: v for k, v in event["artifact_hashes"].items() if k not in state_paths}
            path.write_text(json.dumps(event))
        legacy_head = str(legacy[-1][1])
        legacy_certificate = self.save("completion.json", {
            "schema_version": 2, "run_id": self.run.name, "workflow": "fix", "status": "completed",
            "repos": {"api": {"state_path": legacy_head, "review_budget": {"used_passes": 0}}},
            "artifact_hashes": workflow.seal_files([predecessor, legacy_head])})
        immutable_paths = [path for _, path, _ in legacy] + [Path(legacy_certificate), Path(predecessor)]
        immutable = {path: path.read_bytes() for path in immutable_paths}
        self.new_budget_run("successor", predecessor=predecessor)
        self.c["telemetry_policy"] = {"repair_phase_required": False, "run_local_seals": True}
        self.save("contract.json", self.c)
        self.ready()
        self.implement()
        expected = self.assert_gate_budget(2, 0)
        self.assert_gate_fix_exhausted()
        self.verify_budget_run()
        previous_verified = workflow.validate_history(self.contract, "api")
        self.move("verified")
        certificate = self.run / "completion.json"
        old_path = legacy[1][1]
        old_path.write_bytes(immutable[old_path] + b" ")
        with self.assertRaisesRegex(ValueError, "history SHA-256 mismatch"):
            workflow.complete(self.contract, certificate)
        self.assertFalse(certificate.exists())
        old_path.unlink()
        with self.assertRaisesRegex(ValueError, "Broken lifecycle event sequence"):
            workflow.validate_history(self.contract, "api")
        old_path.write_bytes(immutable[old_path])
        workflow.complete(self.contract, certificate)
        record = state.load(certificate)
        self.assertEqual(expected, record["repos"]["api"]["gate_fix_budget"])
        audit = workflow.validate_history(self.contract, "api")
        self.assertEqual(audit["history_sha256"], record["repos"]["api"]["gate_fix_history_sha256"])
        self.assertEqual(immutable, {path: path.read_bytes() for path in immutable})
        stale = copy.deepcopy(record)
        stale["repos"]["api"].update(state_path=previous_verified["state_path"],
                                     gate_fix_history_sha256=previous_verified["history_sha256"])
        certificate.write_text(json.dumps(stale))
        with self.assertRaisesRegex(ValueError, "latest sealed repository state"):
            workflow.validate_history(self.contract, "api")
        record["repos"]["api"]["gate_fix_budget"]["historical_used_attempts"] = 0
        certificate.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "certificate gate-fix budget/history mismatch"):
            workflow.validate_history(self.contract, "api")
        del record["repos"]["api"]
        certificate.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "missing a contract repository"):
            workflow.validate_history(self.contract, "api")

    def test_gate_fix_successor_requires_exact_latest_source(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        origin = self.contract
        self.new_budget_run("successor", predecessor=origin)
        item = self.c["budget_continuity"][0]
        original = copy.deepcopy(item)
        item.pop("source_history_sha256")
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "requires source history SHA-256"):
            self.move("initialized")
        item.update(original)
        item["source_contract_path"] = self.contract
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "cycle/current run"):
            self.move("initialized")
        item.update(original)
        path = workflow.history(Path(origin).parent / "api")[-2][1]
        item.update(source_state_path=str(path), source_state_sha256=workflow.sha(path))
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "Continuity state seal mismatch"):
            self.move("initialized")
        item.update(original)
        item["source_history_sha256"] = "a" * 64
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "history SHA-256 mismatch"):
            self.move("initialized")
        item.update(original)
        self.c["budget_continuity"].append(copy.deepcopy(item))
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "Duplicate budget continuity scope"):
            self.move("initialized")
        self.c["budget_continuity"].pop()
        successor = self.save("contract.json", self.c)
        self.new_budget_run("unrelated")
        self.c["budget_work_items"] = {"api": "other-work"}
        self.save("contract.json", self.c)
        self.ready()
        audit = workflow.validate_history(self.contract, "api")
        item.update(source_contract_path=self.contract, source_contract_sha256=workflow.sha(self.contract),
                    source_state_path=audit["state_path"], source_state_sha256=audit["state_sha256"],
                    source_history_sha256=audit["history_sha256"])
        draft = state.load(successor)
        draft["budget_continuity"] = [item]
        Path(successor).write_text(json.dumps(draft))
        with self.assertRaisesRegex(ValueError, "source work item mismatch"):
            workflow.contract(successor)

    def test_gate_fix_recovery_counts_independent_runs_and_passes_budget_forward(self):
        sources = []
        for name in ("run-1", "independent"):
            if name != self.run.name:
                self.new_budget_run(name)
            self.ready()
            self.implement()
            self.record_gate_fix()
            audited = workflow.validate_history(self.contract, "api")
            sources.append({"run_id": name, "contract_path": self.contract,
                            "contract_sha256": workflow.sha(self.contract), "state_path": audited["state_path"],
                            "state_sha256": audited["state_sha256"], "history_sha256": audited["history_sha256"],
                            "used_passes": 0})
        self.new_budget_run("recovery")
        decision = {"repo": "api", "work_item": "work-1", "approved_by": "user",
                    "user_authorization": "Reconcile both histories and approve one additional review pass",
                    "approval_question": "Reconcile and approve a review pass?", "reason": "Reconcile histories",
                    "approved_at": "2026-01-01T00:00:00Z", "additional_passes": 1,
                    "used_passes": 0, "effective_limit": 4, "recovery_sources": sources}
        decision_path = self.save("recovery.json", decision)
        item = {**decision, "decision_path": decision_path, "decision_sha256": workflow.sha(decision_path)}
        self.c["budget_continuity"] = [item]
        self.c["successor_scopes"] = [{"repo": "api", "work_item": "work-1"}]
        self.save("contract.json", self.c)
        sources[1]["history_sha256"] = "b" * 64
        self.save("recovery.json", decision)
        item["decision_sha256"] = workflow.sha(decision_path)
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "source history SHA-256 mismatch"):
            self.move("initialized")
        sources[1]["history_sha256"] = audited["history_sha256"]
        self.save("recovery.json", decision)
        item["decision_sha256"] = workflow.sha(decision_path)
        self.save("contract.json", self.c)
        self.ready()
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(4, status["limit"])
        self.assertEqual(2, status["gate_fix_budget"]["historical_used_attempts"])
        self.new_budget_run("after-recovery", predecessor=self.contract)
        self.ready()
        self.implement()
        self.assert_gate_budget(2, 0)
        self.assert_gate_fix_exhausted()

    def test_gate_fix_over_budget_legacy_run_cannot_repair_after_upgrade(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        predecessor = self.contract
        self.new_budget_run("legacy-successor")
        self.ready()
        self.implement()
        self.record_gate_fix()
        self.record_gate_fix()

        # Build the format produced before gate-fix continuity existed, including its old local count.
        legacy_events = workflow.history(self.run / "api")
        self.c["budget_continuity"] = []
        self.c["successor_scopes"] = [{"repo": "api", "work_item": "work-1"}]
        audit = workflow.validate_history(predecessor, "api")
        decision = self.save("decision.txt", {"approved": "Continue approved work"})
        self.c["budget_continuity"].append({
            "repo": "api", "work_item": "work-1", "approved_by": "user",
            "user_authorization": "Continue approved work", "reason": "Continue work",
            "approved_at": "2026-01-01T00:00:00Z", "decision_path": decision,
            "decision_sha256": workflow.sha(decision), "source_contract_path": predecessor,
            "source_contract_sha256": workflow.sha(predecessor), "source_state_path": audit["state_path"],
            "source_state_sha256": audit["state_sha256"], "used_passes": 0, "effective_limit": 3})
        self.save("contract.json", self.c)
        state_paths = {str(path) for _, path, _ in legacy_events}
        for _, path, event in legacy_events:
            event.pop("gate_fix_budget")
            event.pop("gate_fix_sources_sha256")
            event["artifact_hashes"] = {k: v for k, v in event["artifact_hashes"].items() if k not in state_paths}
            event["artifact_hashes"][self.contract] = workflow.sha(self.contract)
            path.write_text(json.dumps(event))
        immutable = {path: path.read_bytes() for _, path, _ in legacy_events}
        self.assert_gate_budget(1, 2)
        self.assert_gate_fix_exhausted()
        self.assertEqual(immutable, {path: path.read_bytes() for path in immutable})
        self.assert_gate_budget(1, 2)

    def test_plan_gap_budget_and_cap_cannot_reset(self):
        self.ready()
        self.implement()
        for number in (1, 2, 3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"gap {number}")
            event = self.move("edited-unverified", action="plan-gap", review_fix_count=0)
            self.assertEqual(number, event["review_fix_count"])
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.move("edited-unverified", action="plan-gap")
        self.move("capped", reason="repair budget exhausted")
        with self.assertRaises(ValueError):
            self.move("ready", review_fix_count=0)

    def test_cross_repo_evidence_invalidated_by_producer_change(self):
        producer = self.root / "producer"
        producer.mkdir()
        source = producer / "producer.txt"
        source.write_text("api-v1")
        manifest = self.save("producer-source.json", state.capture(producer, ["producer.txt"]))
        self.c["repos"].append("sdk")
        self.c["repos"] = ["sdk", "api"]
        self.c["repo_paths"]["sdk"] = str(producer)
        self.c["criteria"][0]["repos"].append("sdk")
        self.c["criteria"][0]["assessment_repo"] = "api"
        p = self.evidence("fix.ac-1", source=self.initial)
        record = state.load(p)
        with self.assertRaisesRegex(ValueError, "Missing cross-repo source binding"):
            workflow.proof(self.c, "api", p, state.checked_manifest(self.initial), "fix.ac-1")
        record["dependency_manifests"] = {"sdk": manifest}
        self.save(Path(p).name, record)
        workflow.proof(self.c, "api", p, state.checked_manifest(self.initial), "fix.ac-1")
        source.write_text("api-v2")
        with self.assertRaisesRegex(ValueError, "Stale"):
            workflow.proof(self.c, "api", p, state.checked_manifest(self.initial), "fix.ac-1")

    def test_claimed_verified_matrix_requires_current_proof(self):
        self.ready()
        self.source.write_text("after")
        p = self.evidence("fix.ac-1", source=self.initial)
        m = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "null result",
            "status": "verified", "reason": "claimed proof", "evidence_paths": [p]}]))
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.move("implemented", matrix_path=m)

    def test_unverified_matrix_still_checks_supplied_evidence(self):
        evidence = self.evidence("fix.ac-1")
        record = state.load(evidence)
        record["data_scope"] = "wrong scope"
        self.save(Path(evidence).name, record)
        matrix_path = self.save("unverified-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "result",
            "status": "unverified", "reason": "pending", "evidence_paths": [evidence]}]))
        with self.assertRaisesRegex(ValueError, "Wrong evidence data_scope"):
            workflow.matrix(self.c, "api", matrix_path, state.checked_manifest(self.initial))
        record["data_scope"] = "null"
        self.save(Path(evidence).name, record)
        workflow.matrix(self.c, "api", matrix_path, state.checked_manifest(self.initial))

    def test_deliverable_snapshot_detects_unpublished_or_changed_file(self):
        published = self.root / "report.txt"
        published.write_text("first")
        self.c["deliverables"] = {"api": [{"id": "report", "path": str(published),
                                              "criterion_ids": ["fix.ac-1"]}]}
        self.save("contract.json", self.c)
        manifest = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshots/1"))
        value = workflow.contract(self.contract)
        workflow.validate_deliverables(value, "api", manifest)
        published.write_text("second")
        with self.assertRaisesRegex(ValueError, "differs"):
            workflow.validate_deliverables(value, "api", manifest)
        second = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshots/2"))
        workflow.validate_deliverables(value, "api", second)
        self.assertTrue(Path(manifest).is_file())

    def test_check_input_snapshots_detect_change(self):
        input_file = self.root / "input.txt"
        input_file.write_text("original")
        paths = workflow.snapshot_inputs([str(input_file)], self.run / "input-snapshot", self.repo, [])
        workflow.check_inputs_unchanged(paths)
        input_file.write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed during execution"):
            workflow.check_inputs_unchanged(paths)



    def test_large_store_snapshot_streams_and_preserves_legacy_local_copy(self):
        path = self.external_delivery()
        size = 64 * 1024 * 1024
        with path.open("wb") as handle:
            handle.truncate(size)
        small = self.root / "small.txt"
        small.write_text("local")
        self.c["deliverables"]["api"].append({"id": "small", "path": str(small), "criterion_ids": ["fix.ac-1"]})
        self.save("contract.json", self.c)
        out = self.run / "streamed"
        tracemalloc.start()
        try:
            manifest = workflow.snapshot_deliverables(self.contract, "api", str(out))
            value = workflow.contract(self.contract)
            workflow.validate_deliverables(value, "api", manifest)
            self.assertLess(tracemalloc.get_traced_memory()[1], 8 * 1024 * 1024)
        finally:
            tracemalloc.stop()
        external, local = state.load(manifest)["deliverables"]
        self.assertEqual((size, workflow.sha(path)), (external["size"], external["sha256"]))
        self.assertNotIn("snapshot", external)
        self.assertEqual(b"local", Path(local["snapshot"]).read_bytes())
        self.assertEqual({"manifest.json", "1.snapshot"}, {file.name for file in out.iterdir()})
        self.assertLess(Path(manifest).stat().st_size, 2048)

    def test_store_rejects_replacement_disappearance_and_root_change(self):
        path = self.external_delivery()
        path.write_bytes(b"same bytes")
        result = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        value = workflow.contract(self.contract)
        swap = path.with_suffix(".new")
        swap.write_bytes(path.read_bytes())
        swap.replace(path)
        with self.assertRaisesRegex(ValueError, "differs"):
            workflow.validate_deliverables(value, "api", result)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "Cannot open STORE file"):
            workflow.validate_deliverables(value, "api", result)
        path.parent.rename(path.parent.with_name("old-store"))
        path.parent.mkdir()
        path.write_bytes(b"same bytes")
        with self.assertRaisesRegex(ValueError, "root identity changed"):
            workflow.validate_deliverables(value, "api", result)

    def test_store_rejects_traversal_links_exclusions_and_mid_read_swap(self):
        path = self.external_delivery()
        outside = self.root / "outside.txt"
        outside.write_bytes(b"outside")
        entry = self.c["deliverables"]["api"][0]
        entry["path"] = str(path.parent) + "/../outside.txt"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "traversal"):
            workflow.contract(self.contract)
        entry["path"] = str(path)
        self.save("contract.json", self.c)
        path.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "regular"):
            workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        path.unlink()
        os.link(outside, path)
        with self.assertRaisesRegex(ValueError, "one link"):
            workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        path.unlink()
        path.write_bytes(b"initial bytes")
        value = workflow.with_read_policy(workflow.contract(self.contract), [(str(path.parent), [path.name])])
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.store_file(value, str(path), "data")
        read = os.read
        replacement = path.with_suffix(".new")
        replacement.write_bytes(path.read_bytes())

        def replace_during_read(fd, size):
            if replacement.exists():
                replacement.replace(path)
            return read(fd, size)

        with patch.object(workflow.store.os, "read", side_effect=replace_during_read):
            with self.assertRaisesRegex(ValueError, "changed while reading"):
                workflow.snapshot_deliverables(self.contract, "api", str(self.run / "snapshot"))
        self.assertFalse((self.run / "snapshot").exists())

    def test_execution_binding_rejects_wrong_producer(self):
        log = self.run / "execution.log"
        log.write_text("ok")
        execution = self.save("execution.json", {"producer": "implementer", "command": "check", "exit_code": 0,
                                                   "log": str(log)})
        record = {"execution_record": execution, "artifact_paths": [execution, str(log)],
                  "producer": "orchestrator", "command": "check", "exit_code": 0}
        with self.assertRaisesRegex(ValueError, "producer"):
            workflow.execution_binding(record)

    def test_submission_collects_multiple_bad_evidence_paths(self):
        matrix_path = self.save("bad-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "result",
            "status": "unverified", "reason": "pending", "evidence_paths": ["relative", "also-relative"]}]))
        errors = workflow.submission_evidence_errors(self.c, "api", matrix_path,
                                                       state.checked_manifest(self.initial), "criteria")
        self.assertEqual(len(errors), 2)

    def test_from_review_requires_pre_review_and_author_handoff(self):
        self.c["from_review"] = True
        self.save("contract.json", self.c)
        self.ready()
        with self.assertRaisesRegex(ValueError, "Illegal transition"):
            self.move("reviewed", review_path=self.review())
        m = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "original scenario",
            "status": "unverified", "reason": "author submitted code", "evidence_paths": []}]))
        self.move("pre-review-passed", matrix_path=m, pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "author handoff"):
            self.move("edited-unverified", action="plan-gap")
        self.move("handoff", reason="author must repair")
        # Handoff preserves review/counters and cannot fabricate completed verification.
        with self.assertRaises(ValueError):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_packet_and_record_evidence_cli(self):
        self.ready()
        self.source.write_text("after")
        self.save("scope.json", ["source.txt"])
        packet = self.run / "api/packet-1"
        command = ["python3", "-I", "-B", str(SCRIPT), "packet", "--contract", self.contract,
                   "--repo", "api", "--scope", self.scope, "--baseline", str(self.base), "--out", str(packet)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("source.txt", state.load(packet / "index.json")["changed_since_review"])
        self.assertTrue(state.load(packet / "delta.json")["changes"])
        evidence = self.evidence("fix.ac-1")
        output = self.run / "recorded-proof.json"
        command = ["python3", "-I", "-B", str(SCRIPT), "record-evidence", "--contract", self.contract,
                   "--repo", "api", "--file", evidence, "--out", str(output)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        record = state.load(output)
        self.assertEqual(2, record["schema_version"])
        self.assertTrue(record["artifact_hashes"])




    def test_repair_phase_rejects_bad_binding_before_dispatch(self):
        self.policy_reviewed()
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        out = self.run / "telemetry/early-repair-start.json"
        fields = dict(phase_id="early-repair", phase="review-fix", event="phase-start", repo="api",
                      action="plan-gap", agent_id="original-1", round=previous["latest_review_round"],
                      previous_state_path=str(previous_path), previous_state_sha256=workflow.sha(previous_path))
        with self.assertRaisesRegex(ValueError, "previous state mismatch"):
            workflow.phase_from_flags(self.contract, str(out), **{**fields, "previous_state_sha256": "wrong"})
        self.assertFalse(out.exists())
        workflow.phase_from_flags(self.contract, str(out), **fields)
        end = self.run / "telemetry/early-repair-end.json"
        with self.assertRaisesRegex(ValueError, "end/start binding mismatch"):
            workflow.phase_from_flags(self.contract, str(end), **{**fields, "event": "phase-end", "status": "passed", "round": 999})
        self.assertFalse(end.exists())
        workflow.phase_from_flags(self.contract, str(end), **{**fields, "event": "phase-end", "status": "passed"})

    def test_fresh_repair_requires_bound_capsule_and_new_author(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.policy_reviewed()
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        manifest = self.capture("fresh-capsule-manifest.json")
        capsule = self.save("fresh-capsule.json", self.artifact(written_by="original-1",
                            source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        fields = dict(phase_id="fresh-repair", phase="review-fix", repo="api", action="plan-gap",
                      agent_id="original-1", round=previous["latest_review_round"],
                      previous_state_path=str(previous_path), previous_state_sha256=workflow.sha(previous_path))
        start = self.run / "telemetry/fresh-repair-start.json"
        with self.assertRaisesRegex(ValueError, "absolute path"):
            workflow.phase_from_flags(self.contract, str(start), event="phase-start", **fields)
        outside = self.root / "outside-capsule-manifest.json"
        outside.write_text("{}")
        outside_capsule = self.save("outside-capsule.json", self.artifact(
            written_by="original-1", source_fingerprint=previous["source_fingerprint"], manifest_path=str(outside)))
        original_load = workflow.guarded_load

        def refuse_outside(path, value):
            if Path(path) == outside:
                raise AssertionError("external manifest was read")
            return original_load(path, value)

        with patch.object(workflow, "guarded_load", side_effect=refuse_outside):
            with self.assertRaisesRegex(ValueError, "manifest must be run-local"):
                workflow.phase_from_flags(self.contract, str(start), event="phase-start",
                                          capsule_path=outside_capsule, **fields)
        workflow.phase_from_flags(self.contract, str(start), event="phase-start", capsule_path=capsule, **fields)
        end = self.run / "telemetry/fresh-repair-end.json"
        with self.assertRaisesRegex(ValueError, "new author"):
            workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed",
                                      capsule_path=capsule, **fields)
        workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="passed", capsule_path=capsule,
                                  **{**fields, "agent_id": "fresh-author"})

    def test_phase_binding_recovery_records_fresh_author(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.enable_policy()
        self.ready()
        self.implement()
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong output", "recommendation": "fix result",
                   "failure_scenario": "null returns wrong result", "verification_expectation": "assert null output",
                   "criterion_ids": ["fix.ac-1"], "verification_kind": "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        before = self.capture("recovery-before.json")
        capsule = self.save("recovery-before-capsule.json", self.artifact(written_by="original-1",
                            source_fingerprint=previous["source_fingerprint"], manifest_path=before))
        phase = self.repair_pair("arbitrary-repair", action="review-fix", end_changes={"agent_id": "fresh-author"})
        self.source.write_text("fixed by fresh author\n")
        self.move("blocked", reason="missing capsule telemetry binding")
        blocked_path, blocked = workflow.history(self.run / "api")[-1][1:]
        after = self.capture("recovery-after.json")
        result_capsule = self.save("recovery-after-capsule.json", self.artifact(written_by="fresh-author",
                                   source_fingerprint=blocked["source_fingerprint"], manifest_path=after))
        recovery = self.save("recovery.json", self.artifact(kind="ship-phase-binding-recovery-v1",
            reason="fresh-author handoff capsule_path was omitted from immutable phase events",
            user_authorization="User approved recovery", blocked_state_path=str(blocked_path),
            blocked_state_sha256=workflow.sha(blocked_path), preceding_state_path=str(previous_path),
            preceding_state_sha256=workflow.sha(previous_path), phase_id=phase, capsule_path=capsule,
            new_author_agent_id="fresh-author", result_capsule_path=result_capsule))
        for field, value, message in (("user_authorization", "", "Invalid phase-binding recovery"),
                                      ("phase_id", "../foreign", "recorded repair phase"),
                                      ("blocked_state_sha256", "bad", "state binding mismatch")):
            altered = dict(state.load(recovery), **{field: value})
            bad = self.save(f"recovery-bad-{field}.json", altered)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, message):
                workflow.phase_binding_recovery(self.contract, workflow.contract(self.contract), "api",
                                                {"phase_binding_recovery_path": bad},
                                                workflow.history(self.run / "api"), state.checked_manifest(after))
        proof_path = self.evidence("fix.ac-1")
        proof = state.load(proof_path)
        proof["claims"] = [{"id": "api-1", "assertion": "correct output"}]
        self.save(str(Path(proof_path).relative_to(self.run)), proof)
        applied = self.save("recovery-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "output checked", "verification_kind": "empirical",
            "evidence_paths": [proof_path]}], failed=[], skipped=[]))
        event = self.move("edited-unverified", action="review-fix", repair_phase_id=phase,
                          phase_binding_recovery_path=recovery, applied_path=applied,
                          capsule_handoff={"capsule_path": capsule, "new_agent_id": "fresh-author"})
        self.assertEqual("fresh-author", event["current_author_agent_id"])
        self.assertEqual(1, event["review_fix_count"])

    def test_policy_types_and_legacy_absence(self):
        self.assertNotIn("telemetry_policy", workflow.contract(self.contract))
        for policy in (None, [], {}, {"repair_phase_required": 1}, {"repair_phase_required": "true"}):
            self.c["telemetry_policy"] = policy
            self.save("contract.json", self.c)
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "telemetry_policy"):
                workflow.contract(self.contract)
        self.c["telemetry_policy"] = {"repair_phase_required": False}
        self.save("contract.json", self.c)
        workflow.contract(self.contract)

    def test_policy_current_request_missing_open_and_foreign_pair(self):
        self.policy_reviewed()
        self.source.write_text("repair")
        with self.assertRaisesRegex(ValueError, "current request repair_phase_id"):
            self.move("edited-unverified", action="plan-gap")
        with self.assertRaisesRegex(ValueError, "Missing absolute file"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id="missing")
        self.repair_pair("open", close=False)
        with self.assertRaisesRegex(ValueError, "Missing absolute file"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id="open")
        for index, changes in enumerate(({"agent_id": "foreign"}, {"action": "review-fix"},
                {"previous_state_sha256": "wrong"}, {"previous_state_path": self.initial},
                {"round": 99}, {"repo": None}, {"phase": "gate-fix"},
                {"at": "2020-01-01T00:00:00Z"})):
            identifier = self.repair_pair(f"foreign-{index}", start_changes=changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "binding mismatch|timestamp"):
                self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_policy_seals_reuse_and_identity_override(self):
        self.policy_reviewed()
        identifier = self.repair_pair()
        self.source.write_text("repair")
        event = self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        for suffix in ("start", "end"):
            self.assertIn(str(self.run / f"telemetry/{identifier}-{suffix}.json"), event["artifact_hashes"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("reviewed", review_path=self.review())
        with self.assertRaisesRegex(ValueError, "already used"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        with self.assertRaisesRegex(ValueError, "current request repair_phase_id"):
            self.move("edited-unverified", action="plan-gap")
        with self.assertRaisesRegex(ValueError, "original implementer"):
            self.move("edited-unverified", action="plan-gap", original_agent_id="other")
        path = self.run / f"telemetry/{identifier}-end.json"
        path.write_text(path.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id="new")

    def test_policy_block_unblock_requires_repair_then_can_complete(self):
        self.policy_reviewed()
        self.move("blocked", reason="safe runtime temporarily unavailable")
        self.source.write_text("repair while blocked")
        with self.assertRaisesRegex(ValueError, "Source changed without recorded repair"):
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        with self.assertRaisesRegex(ValueError, "Repo not verified"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        identifier = self.repair_pair(status="blocked")
        self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_policy_blocked_snapshots_cannot_absorb_unrecorded_edits(self):
        self.policy_reviewed()
        self.source.write_text("partially repaired before blocked snapshot")
        self.move("blocked", reason="repair interrupted")
        self.move("blocked", reason="still awaiting safe runtime")
        self.move("handoff", reason="await original author")
        with self.assertRaisesRegex(ValueError, "Source changed without recorded repair"):
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        with self.assertRaisesRegex(ValueError, "Source changed without recorded repair"):
            self.move("reviewed", review_path=self.review())

    def test_policy_unchanged_block_unblock_remains_legal(self):
        self.policy_reviewed()
        self.move("blocked", reason="runtime temporarily unavailable, no source edits")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_legacy_policy_absent_block_unblock_keeps_existing_behavior(self):
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
        self.source.write_text("legacy repair")
        self.move("blocked", reason="legacy interrupted edit")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_policy_from_review_handoff_edits_need_explicit_repair_record(self):
        self.enable_policy()
        self.test_from_review_requires_pre_review_and_author_handoff()
        self.source.write_text("author repair")
        with self.assertRaisesRegex(ValueError, "Source changed without recorded repair"):
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.move("blocked", reason="author repair awaiting recording")
        self.move("edited-unverified", action="plan-gap", author_handoff="original author repair result")
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        self.verify()
        workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_policy_cannot_reset_source_anchor_by_restarting_implementation(self):
        self.enable_policy()
        self.test_from_review_requires_pre_review_and_author_handoff()
        preflight = self.save("later-blocked-preflight.json", self.artifact(
            status="blocked", reason="runtime unavailable after review"))
        self.move("preflight-blocked", preflight_path=preflight, reason="runtime unavailable after review")
        with self.assertRaisesRegex(ValueError, "cannot restart implementation"):
            self.move("implemented", matrix_path="missing")

    def test_policy_unused_pair_cannot_bind_an_older_state(self):
        self.policy_reviewed()
        identifier = self.repair_pair()
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        with self.assertRaisesRegex(ValueError, "binding mismatch"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_policy_original_identity_is_sealed_and_checked_against_origin(self):
        self.policy_reviewed()
        events = workflow.history(self.run / "api")
        original_path = next(path for _, path, event in events if event["status"] == "implemented")
        self.assertIn(str(original_path), events[-1][2]["artifact_hashes"])
        previous_path = events[-1][1]
        record = state.load(previous_path)
        record["original_agent_id"] = "other-agent"
        self.save(str(previous_path.relative_to(self.run)), record)
        identifier = self.repair_pair(start_changes={"agent_id": "other-agent"})
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
        original_path.write_text(original_path.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_policy_start_hash_and_end_timestamp_checked(self):
        self.policy_reviewed()
        identifier = self.repair_pair()
        path = self.run / f"telemetry/{identifier}-end.json"
        record = state.load(path)
        original = dict(record)
        for changes, message in (({"start_sha256": "bad"}, "start hash"),
                                 ({"at": "2099-01-01T00:00:00Z"}, "timestamp"),
                                 ({"at": "2020-01-01T00:00:00Z"}, "timestamp"),
                                 ({"run_id": "other"}, "binding mismatch"),
                                 ({"workflow": "ship"}, "binding mismatch"),
                                 ({"status": "unknown"}, "not closed")):
            self.save(str(path.relative_to(self.run)), {**original, **changes})
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)

    def test_repair_end_cannot_bind_missing_or_forged_checkpoint(self):
        self.policy_reviewed()
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        fields = {"phase_id": "checkpoint", "phase": "review-fix", "repo": "api", "action": "plan-gap",
                  "agent_id": "original-1", "round": previous["latest_review_round"],
                  "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path)}
        start = self.run / "telemetry/checkpoint-start.json"
        end = self.run / "telemetry/checkpoint-end.json"
        workflow.phase_from_flags(self.contract, str(start), event="phase-start", **fields)
        missing = str(self.run / "missing-checkpoint.json")
        with self.assertRaisesRegex(ValueError, "generated by phase"):
            workflow.phase_from_record(self.contract, {**fields, "event": "phase-end", "status": "interrupted",
                "checkpoint_path": missing, "checkpoint_sha256": "a" * 64,
                "at": datetime.now(timezone.utc).isoformat()}, str(end))
        result = workflow.phase_from_flags(self.contract, str(end), event="phase-end", status="interrupted",
                                           checkpoint_path=missing, **fields)
        self.assertNotIn("checkpoint_sha256", result)

    def test_policy_failed_blocked_interrupted_closures_are_unverified(self):
        self.policy_reviewed()
        for index, status in enumerate(("failed", "blocked", "interrupted")):
            identifier = self.repair_pair(f"repair-{index}", status=status)
            self.source.write_text(f"repair {index}")
            event = self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier)
            self.assertEqual("edited-unverified", event["status"])
            with self.assertRaisesRegex(ValueError, "Repo not verified"):
                workflow.complete(self.contract, str(self.run / "completion.json"))
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
            self.move("reviewed", review_path=self.review())

    def test_policy_gate_fix_and_author_handoff_compatibility(self):
        self.policy_reviewed()
        false_failure = self.evidence("gate.tests", status="passed")
        identifier = self.repair_pair("false-gate", action="gate-fix")
        with self.assertRaisesRegex(ValueError, "Required evidence did not pass"):
            self.move("edited-unverified", action="gate-fix", repair_phase_id=identifier,
                      gate_failure_path=false_failure)
        failure = self.evidence("gate.tests", status="failed")
        identifier = self.repair_pair(action="gate-fix", status="failed")
        self.source.write_text("gate repair")
        event = self.move("edited-unverified", action="gate-fix", repair_phase_id=identifier,
                          gate_failure_path=failure)
        self.assertEqual(1, event["gate_fix_count"])
        with self.assertRaises(ValueError):
            self.move("verified", assessment_path="missing")

    def test_policy_capsule_handoff_moves_repair_to_fresh_author(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.policy_reviewed()
        manifest = self.save("capsule-manifest.json", state.capture(self.repo, ["source.txt"]))
        fingerprint = state.capture(self.repo, ["source.txt"])["fingerprint"]
        capsule = self.save("capsule-1.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "other-agent",
            "source_fingerprint": fingerprint, "manifest_path": manifest})
        self.source.write_text("repair")
        # Each attempt needs its own phase: a refused attempt leaves its phase files behind.
        wrong = self.save("capsule-2.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "other-agent",
            "source_fingerprint": fingerprint, "manifest_path": manifest})
        identifier = self.repair_pair("r-wrong", action="plan-gap",
                                      start_changes={"capsule_path": wrong},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": wrong})
        with self.assertRaisesRegex(ValueError, "written by the current author"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                      capsule_handoff={"capsule_path": wrong, "new_agent_id": "fresh-1"})
        stale = self.save("capsule-3.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "original-1",
            "source_fingerprint": "0" * 64, "manifest_path": manifest})
        identifier = self.repair_pair("r-stale", action="plan-gap",
                                      start_changes={"capsule_path": stale},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": stale})
        with self.assertRaisesRegex(ValueError, "stale"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                      capsule_handoff={"capsule_path": stale, "new_agent_id": "fresh-1"})
        good = self.save("capsule-4.json", {
            "schema_version": 2, "run_id": "run-1", "repo": "api", "written_by": "original-1",
            "source_fingerprint": fingerprint, "manifest_path": manifest})
        # The start must name the predecessor and the capsule; naming the new author there is refused.
        identifier = self.repair_pair("r-badstart", action="plan-gap",
                                      start_changes={"agent_id": "fresh-1", "capsule_path": good},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": good})
        with self.assertRaisesRegex(ValueError, "binding mismatch"):
            self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                      capsule_handoff={"capsule_path": good, "new_agent_id": "fresh-1"})
        identifier = self.repair_pair("r-good", action="plan-gap",
                                      start_changes={"capsule_path": good},
                                      end_changes={"agent_id": "fresh-1", "capsule_path": good})
        event = self.move("edited-unverified", action="plan-gap", repair_phase_id=identifier,
                          capsule_handoff={"capsule_path": good, "new_agent_id": "fresh-1"})
        self.assertEqual("fresh-1", event["current_author_agent_id"])
        self.assertEqual("original-1", event["original_agent_id"])

    def test_review_fix_next_uses_latest_author_after_handoff(self):
        self.test_policy_capsule_handoff_moves_repair_to_fresh_author()
        consumed = self.run / "capsule-4.json"
        old_capsule = state.load(consumed)
        events = workflow.history(self.run / "api")
        with self.assertRaisesRegex(ValueError, "already consumed"):
            workflow.check_repair_capsule(self.contract, workflow.contract(self.contract), "api", str(consumed),
                                          events, "original-1", old_capsule["source_fingerprint"])
        alias = self.run / "capsule-alias.json"
        alias.symlink_to(consumed)
        with self.assertRaisesRegex(ValueError, "already consumed"):
            workflow.check_repair_capsule(self.contract, workflow.contract(self.contract), "api", str(alias),
                                          events, "original-1", old_capsule["source_fingerprint"],
                                          require_local_manifest=True)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static"}
        self.move("needs-fix", review_path=self.review([finding]))
        previous = workflow.history(self.run / "api")[-1][2]
        manifest = self.capture("latest-author-manifest.json")
        capsule = self.save("latest-author-capsule.json", self.artifact(
            written_by="fresh-1", source_fingerprint=previous["source_fingerprint"], manifest_path=manifest))
        decision = workflow.review_fix_next(self.contract, "api", capsule)
        self.assertEqual(("ready", "spawn", "fresh-1"),
                         (decision["status"], decision["action"], decision["inputs"]["current_author_agent_id"]),
                         decision)

    def test_policy_from_review_has_no_fictitious_implementer(self):
        self.enable_policy()
        self.test_from_review_requires_pre_review_and_author_handoff()
        # Resume the same author-owned submitted source without a repair phase.
        self.move("reviewed", review_path=self.review())
        event = self.move("edited-unverified", action="plan-gap", author_handoff="author session result")
        self.assertEqual("edited-unverified", event["status"])
        self.assertNotIn("original_agent_id", event)

    def test_policy_review_fix_preserves_authoritative_finding_proof(self):
        self.enable_policy()
        self.test_review_fix_rounds_proof_and_counters()

    def test_policy_implementation_requires_original_identity(self):
        self.enable_policy()
        self.ready()
        with self.assertRaisesRegex(ValueError, "original implementer"):
            self.move("implemented", matrix_path="missing")

    def test_protected_certification_fields_cannot_be_overridden(self):
        self.ready()
        with self.assertRaisesRegex(ValueError, "certified lifecycle"):
            self.move("implemented", review_fingerprint="fake", matrix_path="missing")


if __name__ == "__main__":
    unittest.main()
