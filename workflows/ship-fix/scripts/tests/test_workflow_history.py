"""Executable v2 lifecycle fixtures, without agents, Docker or product repositories."""

import copy
import fcntl
from datetime import datetime, timedelta, timezone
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

class WorkflowHistoryTests(LifecycleFixture, unittest.TestCase):
    def test_transition_rechecks_publication_guard_before_creating_state(self):
        request = self.save("transition-request.json", {"status": "initialized", "source_manifest": self.initial,
                            "scope_path": self.scope, "baseline_dir": str(self.base)})
        output = self.run / "api" / "state-1.json"
        def expired():
            raise TimeoutError("Original deadline reached")
        with self.assertRaisesRegex(TimeoutError, "Original deadline"):
            workflow.transition(self.contract, "api", request, str(output), before_link=expired)
        self.assertFalse(output.exists())
        workflow.transition(self.contract, "api", request, str(output))
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_deadline_guarded_transition_requires_original_binding(self):
        request = self.save("transition-request.json", {"status": "initialized", "source_manifest": self.initial,
                            "scope_path": self.scope, "baseline_dir": str(self.base)})
        output = self.run / "api" / "state-1.json"
        command = [sys.executable, "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                   "--repo", "api", "--file", request, "--out", str(output), "--autonomous-deadline"]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("requires the selected controller binding", result.stderr)
        self.assertFalse(output.exists())

    def deadline_guarded_transition(self, *, expired, lock_contended=False):
        seconds = 1 if expired or lock_contended else 3600
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": seconds}
        self.save("contract.json", self.c)
        started = datetime.now(timezone.utc) - (timedelta(seconds=.1) if lock_contended else timedelta(minutes=1))
        run_path = self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                                          "repos": ["api"], "started_at": started.isoformat(), "description": "Fix"})
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        scheduler = {"schema_version": 1, "run_id": self.run.name, "contract_path": self.contract,
                     "contract_sha256": workflow.sha(self.contract), "run_sha256": workflow.sha(run_path),
                     "started_at": started.isoformat(), "deadline_at": (started + timedelta(seconds=seconds)).isoformat()}
        (operations / "scheduler-start.json").write_text(json.dumps(scheduler))
        request = self.save("transition-request.json", {"status": "initialized", "source_manifest": self.initial,
                            "scope_path": self.scope, "baseline_dir": str(self.base)})
        output = self.run / "api" / "state-1.json"
        binding = {"contract_path": self.contract, "contract_sha256": workflow.sha(self.contract), "inherited_policy": []}
        command = [sys.executable, "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                   "--repo", "api", "--file", request, "--out", str(output), "--autonomous-deadline",
                   "--access-binding-stdin"]
        if lock_contended:
            descriptor = os.open(self.run, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                result = subprocess.run(command, input=json.dumps(binding), capture_output=True, text=True, timeout=10)
            finally:
                os.close(descriptor)
        else:
            result = subprocess.run(command, input=json.dumps(binding), capture_output=True, text=True)
        return result, output, binding

    def test_deadline_guarded_transition_refuses_expired_original_deadline(self):
        result, output, binding = self.deadline_guarded_transition(expired=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("deadline", result.stderr.lower())
        self.assertFalse(output.exists())
        phase = self.run / "telemetry" / "author-start.json"
        command = [sys.executable, "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                   "--phase-id", "author", "--phase", "implement", "--event", "phase-start", "--repo", "api",
                   "--out", str(phase), "--autonomous-deadline", "--access-binding-stdin"]
        result = subprocess.run(command, input=json.dumps(binding), capture_output=True, text=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("deadline", result.stderr.lower())
        self.assertFalse(phase.exists())

    def test_deadline_guarded_transition_accepts_original_unexpired_deadline(self):
        result, output, _ = self.deadline_guarded_transition(expired=False)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("initialized", json.loads(output.read_text())["status"])

    def test_deadline_guarded_transition_does_not_wait_past_run_deadline(self):
        result, output, _ = self.deadline_guarded_transition(expired=False, lock_contended=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("deadline", result.stderr.lower())
        self.assertFalse(output.exists())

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

    def test_input_snapshot_rejects_symlink_into_excluded_tree(self):
        secret = self.repo / "secret"
        secret.mkdir()
        (secret / "input.txt").write_text("private")
        alias = self.repo / "alias"
        alias.symlink_to(secret, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.snapshot_inputs([str(alias / "input.txt")], self.run / "inputs", self.repo, ["secret"])
        self.assertFalse((self.run / "inputs").exists())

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

    def test_slice_resources_and_parallel_flag_block_batching(self):
        items = [self.slice_item("a", ["app/A"], resources=["scratch-db"]),
                 self.slice_item("b", ["app/B"], resources=["scratch-db"]),
                 self.slice_item("c", ["app/C"], parallel_allowed=False)]
        path = self.schedule(items, cross=["fix.ac-1"], max_parallel=3)
        self.assertEqual(workflow.slice_schedule(self.contract, "api", path)["groups"], [["a"], ["b"], ["c"]])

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



if __name__ == "__main__":
    unittest.main()
