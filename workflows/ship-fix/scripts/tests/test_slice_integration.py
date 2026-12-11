"""Slice lifecycle, parallel batch and predecessor provenance scenarios."""

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import lifecycle_fixtures as fixtures
from slice_fixtures import SliceLifecycleFixture

SCRIPT = fixtures.SCRIPT
workflow = fixtures.workflow
state = fixtures.state


class SliceIntegrationTests(SliceLifecycleFixture, unittest.TestCase):
    def test_integration_checkpoint_rejects_excluded_file_swapped_after_validation(self):
        protected = self.run / "private"
        protected.mkdir()
        secret = protected / "checkpoint.json"
        secret.write_text('{}')
        checkpoint = self.run / "checkpoint.json"
        checkpoint.write_text('{}')
        value = workflow.with_read_policy(workflow.contract(self.contract), ((str(self.run), ("private",)),))
        absolute_file = workflow.absolute_file

        def swap_after_validation(path, policy=None):
            result = absolute_file(path, policy)
            if Path(path) == checkpoint:
                checkpoint.unlink()
                checkpoint.symlink_to(secret)
            return result

        with patch.object(workflow, "absolute_file", side_effect=swap_after_validation):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.integration_checkpoint(value, "api", self.contract, {}, {}, "a", {}, [],
                                                {"integration_path": str(checkpoint)}, {})

    def test_authorized_alignment_preserves_base_and_recertifies_unchanged_dependents(self):
        self.integration_fixture()
        original = workflow.history(self.run / "api/slices/a")[-1][2]
        old_b = workflow.history(self.run / "api/slices/b")[-1][1]
        old_b_hash = workflow.sha(old_b)
        checkpoint = self.save("alignment/a.json", self.integration_request("a"))
        (self.repo / "a.txt").write_text("a2\n")
        edited = self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix",
                                 integration_path=checkpoint, author_agent_id="author-a")
        self.assertEqual(original["base_manifest"], edited["base_manifest"])
        self.assertEqual(original["review_fix_count"], edited["review_fix_count"])
        self.assertIn(checkpoint, edited["artifact_hashes"])
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        self.move_slice("a", "accepted", ["a.txt"])
        self.assertEqual({"a"}, workflow.accepted_slices(self.contract, "api", {"a", "b"}))
        dependent = workflow.history(self.run / "api/slices/b")[-1][2]
        checkpoint_b = self.save("alignment/b.json", self.integration_request("b", "dependency-recheck"))
        self.move_slice("b", "pre-review-passed", ["b.txt"], action="dependency-recheck",
                        integration_path=checkpoint_b,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        self.move_slice("b", "reviewed", ["b.txt"], review_path=self.slice_review("b", ["b.txt"], 2))
        accepted = self.move_slice("b", "accepted", ["b.txt"])
        a_state = workflow.history(self.run / "api/slices/a")[-1][1]
        self.assertEqual({"path": str(a_state), "sha256": workflow.sha(a_state)}, accepted["predecessor_states"]["a"])
        self.assertEqual(old_b_hash, workflow.sha(old_b))
        self.assertEqual(dependent["accepted_files"], accepted["accepted_files"])
        self.assertEqual(dependent["review_fix_count"], accepted["review_fix_count"])
        self.assertEqual(2, accepted["latest_review_round"])
        self.assertEqual({"a", "b"}, workflow.accepted_slices(self.contract, "api", {"a", "b"}))
        with self.assertRaisesRegex(ValueError, "Slice not accepted: c"):
            self.gate("still-partial.json")
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])
        Path(checkpoint_b).write_text("{}")
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "b", strict=True)

    def test_integration_phase_is_bound_to_one_uncharged_slice_event(self):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.integration_fixture()
        checkpoint = self.save("alignment/integration-a.json", self.integration_request("a"))
        previous_path, previous = workflow.history(self.run / "api/slices/a")[-1][1:]
        binding = {"phase_id": "integration-a", "phase": "review-fix", "repo": "api", "slice_id": "a",
                   "action": "integration-fix", "agent_id": previous["author_agent_id"], "round": 1,
                   "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path),
                   "checkpoint_path": checkpoint}
        start_path = self.run / "telemetry/integration-a-start.json"
        end_path = self.run / "telemetry/integration-a-end.json"
        workflow.phase_from_record(self.contract, {**binding, "event": "phase-start",
                                   "at": datetime.now(timezone.utc).isoformat()}, str(start_path))
        (self.repo / "a.txt").write_text("a2\n")
        workflow.phase_from_record(self.contract, {**binding, "event": "phase-end", "status": "passed",
                                   "at": datetime.now(timezone.utc).isoformat()}, str(end_path))
        event = self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix",
                                integration_path=checkpoint, repair_phase_id="integration-a")
        self.assertEqual(previous["review_fix_count"], event["review_fix_count"])
        source = self.contract
        decision = self.save("continuity-decision.json", {"decision": "continue"})
        items = []
        for identifier in ("a", "b"):
            audited = workflow.audit_slice_history(source, "api", identifier, strict=True)
            items.append({"repo": "api", "slice_id": identifier, "source_slice_id": identifier,
                          "work_item": "work-1", "approved_by": "user", "user_authorization": "continue",
                          "reason": "same work", "approved_at": "2026-01-01T00:00:00Z",
                          "used_passes": audited["review_fix_count"], "effective_limit": audited["review_fix_limit"],
                          "source_contract_path": source, "source_contract_sha256": workflow.sha(source),
                          "source_state_path": audited["state_path"], "source_state_sha256": audited["state_sha256"],
                          "source_history_sha256": audited["history_sha256"], "decision_path": decision,
                          "decision_sha256": workflow.sha(decision)})
        successor = self.run.parent / "integration-successor"
        successor.mkdir()
        draft = {**self.c, "run_id": successor.name, "budget_continuity": items,
                 "original_review_base": {"repo": "api", "initial_manifest": self.bases["a"],
                                          "first_touch_baseline": str(self.base)}}
        reservation = workflow.reserve_predecessors(draft, successor / "contract.json", "a" * 64, draft)
        self.assertEqual(1, len(reservation))
        bad = state.load(end_path)
        bad["checkpoint_path"] = str(self.run / "wrong-checkpoint.json")
        end_path.write_text(json.dumps(bad))
        with self.assertRaisesRegex(ValueError, "integration checkpoint binding"):
            workflow.reserve_predecessors(draft, successor / "contract.json", "a" * 64, draft)

    def test_alignment_rejects_foreign_bindings_scope_drift_and_reuse(self):
        self.integration_fixture()
        checkpoint = self.integration_request("a")
        (self.repo / "a.txt").write_text("a2\n")
        with self.assertRaisesRegex(ValueError, "outside the slice"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix")
        variants = [{"repo": "foreign"}, {"slice_id": "b"}, {"author_agent_id": "other"},
                    {"previous_state_sha256": "bad"}, {"contract_sha256": "bad"},
                    {"schedule_sha256": "bad"}, {"authorization_sha256": "bad"},
                    {"start_manifest_sha256": "bad"},
                    {"slice_states": {"b": {"path": "wrong", "sha256": "bad"}}},
                    {"partial_slices": {"c": ["source.txt"]}}, {"mode": "dependency-recheck"}]
        for changes in variants:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                bad = self.save("alignment/bad.json", {**checkpoint, **changes})
                self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=bad)
        valid = self.save("alignment/a.json", checkpoint)
        for name in ("b.txt", "c.txt"):
            old = (self.repo / name).read_text()
            (self.repo / name).write_text("unauthorized change\n")
            with self.subTest(path=name), self.assertRaisesRegex(ValueError, "source changed"):
                self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=valid)
            (self.repo / name).write_text(old)
        (self.repo / "unknown.txt").write_text("unowned\n")
        with self.assertRaisesRegex(ValueError, "foreign source changed"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=valid)
        (self.repo / "unknown.txt").unlink()
        with self.assertRaisesRegex(ValueError, "original slice base"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix",
                            integration_path=valid, base_manifest=self.cap(["a.txt"]))
        with self.assertRaisesRegex(ValueError, "certified slice fields"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix",
                            integration_path=valid, review_fix_count=0)
        self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=valid)
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        self.move_slice("a", "accepted", ["a.txt"])
        with self.assertRaises(ValueError):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=valid)

    def test_dependency_recheck_rejects_source_edits_and_missing_authorization(self):
        self.integration_fixture()
        with self.assertRaisesRegex(ValueError, "Illegal slice transition"):
            self.move_slice("b", "pre-review-passed", ["b.txt"], action="dependency-recheck",
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        checkpoint = self.save("alignment/b.json", self.integration_request("b", "dependency-recheck"))
        (self.repo / "b.txt").write_text("b2\n")
        with self.assertRaisesRegex(ValueError, "authorized integration edits"):
            self.move_slice("b", "pre-review-passed", ["b.txt"], action="dependency-recheck",
                            integration_path=checkpoint,
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        (self.repo / "b.txt").write_text("b1\n")
        # Explicit authorization of a different slice cannot authorize editing this one.
        bad = self.integration_request("b", "repair")
        checkpoint = self.save("alignment/b-edit.json", bad)
        with self.assertRaisesRegex(ValueError, "no authorized integration edits"):
            self.move_slice("b", "edited-unverified", ["b.txt"], action="integration-fix", integration_path=checkpoint)

    def test_alignment_requires_all_foreign_changes_to_have_accepted_or_partial_provenance(self):
        self.integration_fixture()
        checkpoint = self.integration_request("a")
        checkpoint["slice_states"] = {}
        path = self.save("alignment/omitted-sibling.json", checkpoint)
        (self.repo / "a.txt").write_text("a2\n")
        with self.assertRaisesRegex(ValueError, "omits.*sibling"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)
        checkpoint = self.integration_request("a")
        # A manifest captured after the target edit cannot replace the starting state.
        path = self.save("alignment/late-start.json", checkpoint)
        with self.assertRaisesRegex(ValueError, "start differs"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)
        (self.repo / "a.txt").write_text("a1\n")
        checkpoint = self.integration_request("a")
        path = self.save("alignment/head-drift.json", checkpoint)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "foreign HEAD"], check=True, capture_output=True)
        (self.repo / "a.txt").write_text("a2\n")
        with self.assertRaisesRegex(ValueError, "HEAD changed"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)

    def test_alignment_cannot_hide_omitted_siblings_by_restoring_original_base(self):
        self.integration_fixture()
        checkpoint = self.integration_request("a")
        checkpoint["slice_states"] = {}
        path = self.save("alignment/hidden-revert.json", checkpoint)
        before = len(workflow.history(self.run / "api/slices/a"))
        (self.repo / "a.txt").write_text("a2\n")
        (self.repo / "b.txt").write_text("b0\n")
        with self.assertRaisesRegex(ValueError, "foreign source changed"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)
        self.assertEqual(before, len(workflow.history(self.run / "api/slices/a")))
        (self.repo / "b.txt").write_text("b1\n")
        checkpoint["slice_states"] = self.integration_request("a")["slice_states"]
        checkpoint["partial_slices"] = {}
        path = self.save("alignment/hidden-partial-delete.json", checkpoint)
        (self.repo / "c.txt").unlink()
        with self.assertRaisesRegex(ValueError, "foreign source changed"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)
        self.assertEqual(before, len(workflow.history(self.run / "api/slices/a")))

    def test_alignment_cannot_omit_source_changed_before_checkpoint_capture(self):
        self.integration_fixture()
        before = len(workflow.history(self.run / "api/slices/a"))
        # The unauthorized revert precedes capture, so a start/final comparison alone is insufficient.
        (self.repo / "b.txt").write_text("b0\n")
        checkpoint = self.integration_request("a")
        checkpoint["slice_states"] = {}
        path = self.save("alignment/pre-capture-revert.json", checkpoint)
        (self.repo / "a.txt").write_text("a2\n")
        with self.assertRaisesRegex(ValueError, "omits.*sibling"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)
        self.assertEqual(before, len(workflow.history(self.run / "api/slices/a")))
        (self.repo / "a.txt").write_text("a1\n")
        (self.repo / "b.txt").write_text("b1\n")
        (self.repo / "c.txt").unlink()
        checkpoint = self.integration_request("a")
        checkpoint["partial_slices"] = {}
        path = self.save("alignment/pre-capture-delete.json", checkpoint)
        (self.repo / "a.txt").write_text("a2\n")
        with self.assertRaisesRegex(ValueError, "omits authorized partial"):
            self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=path)
        self.assertEqual(before, len(workflow.history(self.run / "api/slices/a")))

    def test_alignment_rejects_head_change_before_checkpoint_for_both_modes(self):
        self.integration_fixture()
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "--allow-empty", "-qm", "HEAD before checkpoint"],
                       check=True, capture_output=True)
        for identifier, mode in (("a", "repair"), ("b", "dependency-recheck")):
            checkpoint = self.save("alignment/head-before-" + identifier + ".json",
                                   self.integration_request(identifier, mode))
            status = "edited-unverified" if mode == "repair" else "pre-review-passed"
            action = "integration-fix" if mode == "repair" else "dependency-recheck"
            before = len(workflow.history(self.run / "api/slices" / identifier))
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, "HEAD changed"):
                self.move_slice(identifier, status, [identifier + ".txt"], action=action,
                                integration_path=checkpoint,
                                pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap([identifier + ".txt"]))])
            self.assertEqual(before, len(workflow.history(self.run / "api/slices" / identifier)))

    def test_authorized_partial_repair_resumes_without_replacing_target_edit_or_history(self):
        checkpoint, _, _, paused = self.integration_resume_fixture()
        path = self.save("alignment/a-resumed.json", checkpoint)
        before = state.load(paused[1])
        resumed = self.move_slice("a", "pre-review-passed", ["a.txt"], action="integration-resume", integration_path=path,
            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.assertEqual(before["base_manifest"], resumed["base_manifest"])
        self.assertEqual(before["review_fix_count"], resumed["review_fix_count"])
        self.assertEqual(before["latest_review_round"], resumed["latest_review_round"])
        self.assertEqual(before, state.load(paused[1]))
        self.assertIn(str(paused[1]), resumed["artifact_hashes"])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        accepted = self.move_slice("a", "accepted", ["a.txt"])
        self.assertEqual(2, accepted["latest_review_round"])
        self.assertEqual("a2\n", (self.repo / "a.txt").read_text())

    def test_partial_repair_resume_rejects_unbound_repair_and_target_drift(self):
        checkpoint, resume, authorization, paused = self.integration_resume_fixture()
        for changes in ({"paused_state_sha256": "bad"}, {"author_agent_id": "other"},
                        {"superseded_checkpoint_sha256": "bad"}, {"before_manifest_sha256": "bad"},
                        {"partial_repair_paths": {"b": ["b.txt"]}}, {"partial_repair_paths": {"c": ["source.txt"]}},
                        {"run_id": "foreign"}, {"slice_id": "b"}):
            approval = self.save("alignment/bad-resume.json", {**resume, **changes})
            auth = {**authorization, "resume_authorization_path": approval,
                    "resume_authorization_sha256": workflow.sha(approval)}
            auth_path = self.save("alignment/bad-resume-auth.json", auth)
            request = {**checkpoint, "authorization_path": auth_path, "authorization_sha256": workflow.sha(auth_path)}
            path = self.save("alignment/bad-resume-checkpoint.json", request)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.move_slice("a", "pre-review-passed", ["a.txt"], action="integration-resume", integration_path=path,
                    pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        path = self.save("alignment/a-resumed.json", checkpoint)
        (self.repo / "a.txt").write_text("a3 unrecorded\n")
        with self.assertRaisesRegex(ValueError, "cannot add target source edits"):
            self.move_slice("a", "pre-review-passed", ["a.txt"], action="integration-resume", integration_path=path,
                pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        (self.repo / "a.txt").write_text("a2\n")
        (self.repo / "b.txt").write_text("unauthorized sibling\n")
        with self.assertRaisesRegex(ValueError, "foreign source changed"):
            self.move_slice("a", "pre-review-passed", ["a.txt"], action="integration-resume", integration_path=path,
                pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.assertEqual(str(paused[1]), str(workflow.history(self.run / "api/slices/a")[-1][1]))

    def test_slice_gate_binds_ignored_dependency_scope_and_rejects_drift(self):
        (self.repo / ".gitignore").write_text("vendor/\n")
        (self.repo / "vendor").mkdir()
        dep = self.repo / "vendor" / "library.js"
        dep.write_text("version one\n")
        for command in (["init", "-q"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
        self.bases = {"a": self.cap(["a.txt"]), "b": self.cap(["b.txt"])}
        dependency_scope = self.save("dependency-scope.json", ["vendor/library.js"])
        scope = ["a.txt", "b.txt", "vendor/library.js"]
        self.initial_repo = self.cap(scope, "repo-initial-with-dep.json")

        def repo_move(status, **kwargs):
            events = workflow.history(self.run / "api")
            self.counter += 1
            request = self.save(f"repo-dep-request-{self.counter}.json", {
                "status": status, "source_manifest": self.cap(scope), "scope_path": self.repo_scope,
                "source_scope_path": dependency_scope, "baseline_dir": str(self.base), **kwargs})
            return workflow.transition(self.contract, "api", request,
                                       str(self.run / "api" / f"state-{len(events) + 1}.json"))

        repo_move("initialized")
        proof = self.evidence("env.runtime", "static", source=self.cap(scope))
        repo_move("ready", preflight_path=self.save("dep-preflight.json", self.artifact(status="passed", evidence_paths=[proof])))
        self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        self.accept("b", "b.txt")
        full = self.cap(scope)
        gate_path = str(self.run / "dep-gate.json")
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo, full, gate_path)
        self.assertEqual(state.load(full)["fingerprint"], state.load(gate_path)["source_fingerprint"])
        matrix = self.save("dep-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "slices a+b", "assertion": "pending",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        repo_move("implemented", matrix_path=matrix, slice_gate_path=gate_path,
                  slice_authors={"a": "author-a", "b": "author-b"})
        dep.write_text("version two\n")
        with self.assertRaisesRegex(ValueError, "not owned by any accepted slice"):
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                                self.cap(scope), str(self.run / "drift-gate.json"))


if __name__ == "__main__":
    unittest.main()
