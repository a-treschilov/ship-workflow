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


class SliceRecoveryTests(SliceLifecycleFixture, unittest.TestCase):
    def test_replacement_carries_slice_started_before_repo_state(self):
        self.replacement_with_partial_slice_repairs()

    def test_slice_only_replacement_reaches_completion_with_fresh_review(self):
        self.replacement_with_partial_slice_repairs(finish_slice_only=True)

    def test_slice_only_replacement_rejects_wip_between_generations(self):
        self.replacement_with_partial_slice_repairs(intervening_wip=True)

    def test_slice_only_review_base_requires_historical_schedule_approval(self):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.accept("a", "a.txt")
        latest = workflow.history(self.run / "api/slices/a")[-1][1]
        item = {"repo": "api", "slice_id": "a", "source_slice_id": "a", "source_contract_path": self.contract,
                "source_state_sha256": workflow.sha(latest), "source_history_sha256": "history"}
        audit = {"state_sha256": item["source_state_sha256"], "state_path": str(latest), "history_sha256": "history"}
        successor = self.run.parent / "approval-successor"
        successor.mkdir()
        value = {**self.c, "run_id": successor.name, "budget_continuity": [item],
                 "original_review_base": {"repo": "api", "initial_manifest": self.bases["a"],
                                          "first_touch_baseline": str(self.base)}}
        original = state.load(self.schedule)
        for field, bad in (("approved_by", ""), ("approved_at", "invalid"), ("schema_version", 99)):
            with self.subTest(field=field):
                self.save("slices-approved.json", {**original, field: bad})
                self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
                self.save("contract.json", self.c)
                with patch.object(workflow, "budget_continuity"), \
                        patch.object(workflow, "audit_slice_history", return_value=audit):
                    with self.assertRaises((ValueError, TypeError)):
                        workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"],
                                                       str(self.base))

    def test_replacement_refuses_uncaptured_glob_source(self):
        self.replacement_with_partial_slice_repairs(extra_unrecorded=True)

    def test_replacement_refuses_unconfirmed_partial_repair(self):
        self.replacement_with_partial_slice_repairs(missing_evidence=True)

    def test_replacement_refuses_completed_partial_repair_without_accounting(self):
        self.replacement_with_partial_slice_repairs(completed_repair=True)

    def test_replacement_recovers_partial_repair_from_fresh_author(self):
        self.replacement_with_partial_slice_repairs(partial_rotation=True)

    def test_dependent_integration_repair_rebinds_predecessor(self):
        self.integration_fixture(edit_b=True)
        old_b = workflow.history(self.run / "api/slices/b")[-1]
        old_a_path = workflow.history(self.run / "api/slices/a")[-1][1]
        checkpoint = self.save("alignment/a.json", self.integration_request("a"))
        (self.repo / "a.txt").write_text("a2\n")
        self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=checkpoint)
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        self.move_slice("a", "accepted", ["a.txt"])
        self.assertNotIn("b", workflow.accepted_slices(self.contract, "api", {"b"}))
        request = self.integration_request("b")
        checkpoint = self.save("alignment/b.json", request)
        stale = self.save("alignment/b-stale.json", {
            **request, "slice_states": {"a": {"path": str(old_a_path), "sha256": workflow.sha(old_a_path)}}})
        (self.repo / "b.txt").write_text("b2\n")
        with self.assertRaisesRegex(ValueError, "Predecessor state changed"):
            self.move_slice("b", "edited-unverified", ["b.txt"], action="integration-fix")
        with self.assertRaisesRegex(ValueError, "Integration sibling state changed"):
            self.move_slice("b", "edited-unverified", ["b.txt"], action="integration-fix", integration_path=stale)
        self.move_slice("b", "edited-unverified", ["b.txt"], action="integration-fix", integration_path=checkpoint)
        self.move_slice("b", "pre-review-passed", ["b.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        self.move_slice("b", "reviewed", ["b.txt"], review_path=self.slice_review("b", ["b.txt"], 2))
        accepted = self.move_slice("b", "accepted", ["b.txt"])
        a_path = workflow.history(self.run / "api/slices/a")[-1][1]
        self.assertEqual(workflow.sha(a_path), accepted["predecessor_states"]["a"]["sha256"])
        self.assertEqual(old_b[2]["base_manifest"], accepted["base_manifest"])

    def test_reaccepting_a_predecessor_makes_dependents_stale(self):
        self.accept("a", "a.txt")
        self.accept("b", "b.txt")
        (self.repo / "a.txt").write_text("a2\n")
        self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", author_agent_id="author-a")
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))],
                        matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        self.move_slice("a", "accepted", ["a.txt"])
        with self.assertRaisesRegex(ValueError, "predecessor a was re-accepted"):
            self.gate()

    def test_continuity_limits_successor_slice_to_two_repairs(self):
        continuity = {"used_passes": 10, "effective_limit": 12}
        with patch.object(workflow, "budget_continuity", side_effect=lambda value, repo, path, slice_id=None:
                          continuity if slice_id == "a" else None):
            self.accept("a", "a.txt")
            touched = ["a.txt"]
            self.move_slice("a", "edited-unverified", touched, action="integration-fix", author_agent_id="author-a")
            self.move_slice("a", "pre-review-passed", touched,
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
            finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                       "category": "Logic", "description": "wrong", "recommendation": "fix",
                       "failure_scenario": "x", "verification_expectation": "assert", "criterion_ids": [],
                       "verification_kind": "static"}
            for cycle in range(3):
                finding["status"] = "new" if cycle == 0 else "recurring"
                number = cycle + 2
                self.move_slice("a", "needs-fix", touched, review_path=self.slice_review("a", touched, number, [finding]))
                applied = self.save(f"continuity-applied-{cycle}.json", self.artifact(round=number, applied=[],
                    failed=[{"id": "api-1", "reason": "unverified"}], skipped=[]))
                if cycle == 2:
                    with self.assertRaisesRegex(ValueError, "Slice review-fix budget exhausted"):
                        self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)
                else:
                    result = self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)
                    self.assertEqual((cycle + 1, 2, 10), (result["review_fix_count"], result["review_fix_limit"],
                                                         result["historical_used_passes"]))
                    self.move_slice("a", "pre-review-passed", touched,
                                    pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])

    def test_scope_amendment_preserves_history_and_rejects_unapproved_changes(self):
        """A reviewed sliced repo may add tracked paths only with a bound amendment."""
        repo_move, matrix, authorization, approved = self.reviewed_scope_amendment()
        events = workflow.history(self.run / "api")
        within_slice = self.save("amendment-within-slice.json", {**authorization, "paths": ["unused.txt"]})
        with self.assertRaisesRegex(ValueError, "belongs to an approved slice"):
            workflow.scope_amendment(self.contract, self.c, "api", within_slice,
                                     events, state.load(self.initial_repo))
        for label, change in (("contract", {"contract_sha256": "bad"}),
                              ("schedule", {"schedule_sha256": "bad"}),
                              ("state", {"previous_state_sha256": "bad"}),
                              ("slice", {"slice_states": {}}),
                              ("author", {"author_agent_id": "wrong"}),
                              ("approval", {"approved_by": "agent"}),
                              ("pattern", {"paths": ["*.txt"]}),
                              ("path", {"paths": ["other.txt"]})):
            bad = self.save(f"bad-amend-{label}.json", {**authorization, **change})
            with self.subTest(label=label), self.assertRaises((ValueError, TypeError)):
                workflow.scope_amendment(self.contract, self.c, "api", bad,
                                         events, state.load(self.initial_repo))
        backup = self.base / "doc.txt"
        backup.write_text("tampered baseline\n")
        with self.assertRaisesRegex(ValueError, "matching first-touch baseline"):
            workflow.scope_amendment(self.contract, self.c, "api", approved,
                                     events, state.load(self.initial_repo))
        backup.write_text("old documentation\n")
        expanded, amended_gate, pair = self.apply_scope_amendment(approved)
        with self.assertRaisesRegex(ValueError, "reviewed plan-gap repair"):
            repo_move("edited-unverified", scope=expanded, action="gate-fix", scope_amendment_path=approved,
                      slice_gate_path=amended_gate)
        with self.assertRaisesRegex(ValueError, "repair_phase_id"):
            repo_move("edited-unverified", scope=expanded, action="plan-gap", scope_amendment_path=approved,
                      slice_gate_path=amended_gate)
        event = repo_move("edited-unverified", scope=expanded, action="plan-gap", scope_amendment_path=approved,
                          slice_gate_path=amended_gate, repair_phase_id=pair)
        self.assertEqual(1, event["review_fix_count"])
        self.assertEqual(approved, event["scope_amendment_path"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaisesRegex(ValueError, "Cannot remove or replace scope amendment"):
            repo_move("pre-review-passed", scope=expanded, scope_amendment_path=None)
        self.finish_scope_amendment(repo_move, matrix, expanded, amended_gate, approved)
        original_amendment = Path(approved).read_bytes()
        Path(approved).write_text(Path(approved).read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")
        Path(approved).write_bytes(original_amendment)
        latest_slice = workflow.history(self.run / "api/slices/a")[-1][1]
        original_slice = latest_slice.read_bytes()
        latest_slice.write_text(latest_slice.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")
        latest_slice.write_bytes(original_slice)
        slice_events = workflow.history(self.run / "api/slices/a")
        later_slice = self.run / "api/slices/a" / f"state-{len(slice_events) + 1}.json"
        later_slice.write_text(json.dumps({**slice_events[-1][2], "sequence": len(slice_events) + 1}))
        with self.assertRaisesRegex(ValueError, "accepted slices changed"):
            workflow.validate_history(self.contract, "api")
        with self.assertRaisesRegex(ValueError, "accepted slices changed"):
            workflow.complete(self.contract, str(self.run / "completion.json"))

    def test_scope_amendment_rejects_gate_with_excluded_seal(self):
        private = self.repo / "private"
        secret = private / "secret"
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        repo_move, _, _, approved = self.reviewed_scope_amendment()
        expanded, gate_path, pair = self.apply_scope_amendment(approved)
        private.mkdir()
        secret.write_text("secret")
        gate = state.load(gate_path)
        gate["artifact_hashes"][str(secret)] = workflow.sha(secret)
        Path(gate_path).write_text(json.dumps(gate))
        before = len(workflow.history(self.run / "api"))
        with patch.object(state, "capture_open", wraps=state.capture_open) as capture:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                repo_move("edited-unverified", scope=expanded, action="plan-gap", scope_amendment_path=approved,
                          slice_gate_path=gate_path, repair_phase_id=pair)
        self.assertNotIn(secret, [call.args[0] for call in capture.call_args_list])
        self.assertEqual(before, len(workflow.history(self.run / "api")))

    def test_cached_predecessor_audit_rechecks_amendment_baseline(self):
        before = self.amended_predecessor(gate_fix=True)
        old_baseline = self.base
        predecessor = self.new_amendment_successor(before)
        lineage = workflow.GateFixLineage(workflow.contract(self.contract), "api")
        lineage.audit(Path(predecessor), set())
        saved = (old_baseline / "doc.txt").read_bytes()
        (old_baseline / "doc.txt").write_text("tampered baseline")
        with self.assertRaisesRegex(ValueError, "matching first-touch baseline"):
            workflow.check_gate_sources_current(lineage.cache)
        (old_baseline / "doc.txt").write_bytes(saved)
        workflow.check_gate_sources_current(lineage.cache)

    def test_successor_schedule_carries_approved_repo_scope(self):
        before = self.amended_predecessor(gate_fix=True)
        predecessor_files = {path: path.read_bytes() for path in self.run.rglob("*") if path.is_file()}
        predecessor_state = state.load(before["state_path"])
        old_baseline = self.base
        amendment = predecessor_state["scope_amendment_path"]
        events = workflow.history(self.run / "api")
        charged = next(event for _, _, event in events if event.get("action") == "plan-gap")
        approval = state.load(amendment)
        checked_inputs = {}
        paths, approved_at = workflow.legacy_amended_scope(
            Path(self.contract), workflow.contract(self.contract), "api", events,
            Path(approval["previous_state_path"]).resolve(), charged, checked_inputs)
        self.assertEqual(["doc.txt"], paths)
        self.assertEqual(workflow.timestamp(approval["approved_at"]), approved_at)
        self.assertEqual(workflow.sha(amendment), checked_inputs[amendment])
        with self.assertRaisesRegex(ValueError, "different predecessor state"):
            workflow.legacy_amended_scope(Path(self.contract), workflow.contract(self.contract), "api", events,
                                          events[-1][1].resolve(), charged, {})
        self.new_amendment_successor(before)
        self.c["original_review_base"] = {"repo": "api", "initial_manifest": predecessor_state["initial_manifest"],
                                         "first_touch_baseline": str(old_baseline)}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "Historical approved paths lack a successor owner: doc.txt"):
            workflow.slice_schedule(self.contract, "api", self.schedule)
        schedule = state.load(self.schedule)
        schedule["carried_repo_scope"] = {"owner": "repo", "paths": ["doc.txt"],
                                           "source_amendment_path": amendment,
                                           "source_amendment_sha256": workflow.sha(amendment)}
        self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        workflow.slice_schedule(self.contract, "api", self.schedule)
        without_base = workflow.contract(self.contract)
        without_base.pop("original_review_base")
        without_base["_pending_replacement"] = True
        with self.assertRaisesRegex(ValueError, "requires original_review_base"):
            workflow.checked_slice_schedule(without_base, "api", self.schedule)
        without_base["original_review_base"] = {"repo": "another-repo"}
        with self.assertRaisesRegex(ValueError, "requires original_review_base"):
            workflow.checked_slice_schedule(without_base, "api", self.schedule)
        without_base["budget_continuity"][0]["recovery_sources"] = [{
            "contract_path": self.c["budget_continuity"][0]["source_contract_path"]}]
        with self.assertRaisesRegex(ValueError, "multiple predecessor histories"):
            workflow.checked_slice_schedule(without_base, "api", self.schedule)
        schedule["carried_repo_scope"]["paths"] = ["source.txt"]
        self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "without predecessor approval"):
            workflow.slice_schedule(self.contract, "api", self.schedule)
        schedule["carried_repo_scope"]["paths"] = ["doc.txt"]
        self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        store_root = self.root.resolve() / "carried-store"
        fixtures.LifecycleFixture.declare_store(self, store_root)
        deliverable_file = store_root / "summary.txt"
        deliverable_file.write_text("verified output\n")
        self.c["deliverables"] = {"api": [{"id": "summary", "path": str(deliverable_file), "store": "data",
                                             "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.save("contract.json", self.c)
        predecessor = self.c["budget_continuity"][0]["source_contract_path"]
        slice_audit = workflow.audit_slice_history(predecessor, "api", "a", strict=True)
        self.c["budget_continuity"][1]["source_history_sha256"] = slice_audit["history_sha256"]
        slice_b = workflow.audit_slice_history(predecessor, "api", "b", strict=True)
        self.c["budget_continuity"].append({**self.c["budget_continuity"][1], "slice_id": "b",
                                            "source_slice_id": "b", "used_passes": slice_b["review_fix_count"],
                                            "source_state_path": slice_b["state_path"],
                                            "source_state_sha256": slice_b["state_sha256"],
                                            "source_history_sha256": slice_b["history_sha256"]})
        self.c["successor_scopes"].append({"repo": "api", "slice_id": "b", "work_item": "work-1"})
        setup = self.run.parent / "setup-to-replace"
        setup.mkdir()
        (setup / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": setup.name,
                                                     "workflow": "fix", "repos": ["api"]}))
        setup_contract = setup / "contract.json"
        old = {**self.c, "run_id": setup.name}
        old.pop("slice_schedules")
        old.pop("original_review_base")
        setup_contract.write_text(json.dumps(old))
        try:
            state.validate_run(str(setup_contract), "first", workflow)
        except (ValueError, OSError):
            pass
        Path(self.contract).unlink()
        draft = self.save("inputs/replacement-contract.json", self.c)
        workflow.replace_setup(str(setup_contract), draft, "Carry the approved scope", bootstrap_policy=())
        self.c = state.load(self.contract)
        state.validate_run(self.contract, "successor", workflow)
        self.base = old_baseline
        self.repo_scope = self.save("carried-repo-scope.json", ["a.txt", "b.txt", "doc.txt"])
        (self.repo / "unrelated-wip.txt").write_text("untouched WIP\n")
        self.initial_repo = self.cap(state.scope_paths(self.repo_scope), "carried-start.json")
        self.bases = {"a": self.cap(["a.txt"]), "b": self.cap(["b.txt"])}
        request = self.save("carried-initialize.json", {"status": "initialized", "source_manifest": self.initial_repo,
                            "scope_path": self.repo_scope, "baseline_dir": str(self.base)})
        workflow.transition(self.contract, "api", request, str(self.run / "api/state-1.json"))
        expanded_scope = self.save("wip-scope.json", ["a.txt", "b.txt", "doc.txt", "unrelated-wip.txt"])
        request = self.save("wip-ready.json", {"status": "ready", "source_manifest": self.initial_repo,
                            "scope_path": expanded_scope, "baseline_dir": str(self.base)})
        with self.assertRaisesRegex(ValueError, "startup differs from predecessor on scoped paths"):
            workflow.transition(self.contract, "api", request, str(self.run / "api/state-2.json"))
        preflight = self.save("carried-preflight.json", self.artifact(status="passed", evidence_paths=[
            self.evidence("env.runtime", "static", source=self.initial_repo)]))
        request = self.save("carried-ready.json", {"status": "ready", "source_manifest": self.initial_repo,
                            "scope_path": self.repo_scope, "baseline_dir": str(self.base),
                            "preflight_path": preflight})
        workflow.transition(self.contract, "api", request, str(self.run / "api/state-2.json"))
        self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        self.accept("b", "b.txt")
        final = self.cap(state.scope_paths(self.repo_scope))
        gate = self.run / "carried-gate.json"
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo, final, str(gate))
        self.assertEqual(["doc.txt"], state.load(gate)["carried_repo_paths"])
        self.assertIn("doc.txt", state.load(gate)["touched_union"])
        self.assertEqual("untouched WIP\n", (self.repo / "unrelated-wip.txt").read_text())
        (self.repo / "unrelated-wip.txt").write_text("changed WIP\n")
        with self.assertRaisesRegex(ValueError, "not owned by any accepted slice"):
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                                self.cap(state.scope_paths(self.repo_scope)), str(self.run / "wip-gate.json"))
        (self.repo / "unrelated-wip.txt").write_text("untouched WIP\n")
        (self.repo / "a.txt").write_text("edited after acceptance\n")
        with self.assertRaisesRegex(ValueError, "Slice a is stale"):
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                                self.cap(state.scope_paths(self.repo_scope)), str(self.run / "stale-gate.json"))
        (self.repo / "a.txt").write_text("a1\n")
        starting = {}
        for identifier in ("a", "b"):
            event = workflow.history(self.run / "api/slices" / identifier)[-1]
            starting[identifier] = {"state_path": str(event[1]), "state_sha256": workflow.sha(event[1]),
                                    "author_agent_id": event[2]["author_agent_id"]}
        start = self.cap(state.scope_paths(self.repo_scope))
        authorization = self.save("carried-alignment-authorization.json", self.artifact(
            user_authorization="Approve repair and dependent recheck", approved_at=datetime.now(timezone.utc).isoformat(),
            contract_sha256=workflow.sha(self.contract), schedule_sha256=workflow.sha(self.schedule),
            starting_slices=starting, start_manifest_path=start, start_manifest_sha256=workflow.sha(start),
            partial_slices={}, edit_paths={"a": ["a.txt"]}, recertify_slices=["b"]))
        def checkpoint(identifier, sibling, mode):
            event = workflow.history(self.run / "api/slices" / identifier)[-1]
            other = workflow.history(self.run / "api/slices" / sibling)[-1]
            snapshot = self.cap(state.scope_paths(self.repo_scope))
            return self.save(f"carried-checkpoint-{identifier}.json", self.artifact(
                slice_id=identifier, mode=mode, user_authorization="Approve alignment checkpoint",
                author_agent_id=event[2]["author_agent_id"], previous_state_path=str(event[1]),
                previous_state_sha256=workflow.sha(event[1]), contract_sha256=workflow.sha(self.contract),
                schedule_sha256=workflow.sha(self.schedule), authorization_path=authorization,
                authorization_sha256=workflow.sha(authorization), start_manifest=snapshot,
                start_manifest_sha256=workflow.sha(snapshot), at=datetime.now(timezone.utc).isoformat(),
                slice_states={sibling: {"path": str(other[1]), "sha256": workflow.sha(other[1])}},
                partial_slices={}))
        checkpoint_a = checkpoint("a", "b", "repair")
        (self.repo / "a.txt").write_text("a2 after acceptance\n")
        self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=checkpoint_a)
        self.move_slice("a", "pre-review-passed", ["a.txt"], pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        self.move_slice("a", "accepted", ["a.txt"])
        with self.assertRaisesRegex(ValueError, "predecessor a was re-accepted"):
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                                self.cap(state.scope_paths(self.repo_scope)), str(self.run / "dependent-stale-gate.json"))
        checkpoint_b = checkpoint("b", "a", "dependency-recheck")
        self.move_slice("b", "pre-review-passed", ["b.txt"], action="dependency-recheck",
                        integration_path=checkpoint_b,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        self.move_slice("b", "reviewed", ["b.txt"], review_path=self.slice_review("b", ["b.txt"], 2))
        self.move_slice("b", "accepted", ["b.txt"])
        gate = self.run / "carried-fresh-gate.json"
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                            self.cap(state.scope_paths(self.repo_scope)), str(gate))
        matrix = self.save("carried-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "both slices", "assertion": "pending",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        def repo_move(status, **fields):
            events = workflow.history(self.run / "api")
            self.counter += 1
            request_path = self.save(f"carried-request-{self.counter}.json", {
                "status": status, "source_manifest": self.cap(state.scope_paths(self.repo_scope)),
                "scope_path": self.repo_scope, "baseline_dir": str(self.base), **fields})
            return workflow.transition(self.contract, "api", request_path,
                                       str(self.run / "api" / f"state-{len(events) + 1}.json"))
        repo_move("implemented", matrix_path=matrix, slice_gate_path=str(gate),
                  slice_authors={"a": "author-a", "b": "author-b"}, original_agent_id="original-1")
        delivery = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "carried-delivery"))
        proof = self.reviewed_artifact(self.evidence("early.tests", source=self.cap(state.scope_paths(self.repo_scope))),
                                       delivery)
        repo_move("pre-review-passed", matrix_path=matrix, deliverable_manifest_path=delivery,
                  pre_review_evidence_paths=[proof])
        packet = self.run / "carried-review-packet"
        workflow.packet(self.contract, "api", self.repo_scope, str(self.base), str(packet))
        review_path = self.slice_review("a", state.scope_paths(self.repo_scope), 1)
        review = state.load(review_path)
        review["packet_path"] = str(packet / "index.json")
        review["packet_sha256"] = workflow.sha(review["packet_path"])
        Path(review_path).write_text(json.dumps(review))
        repo_move("reviewed", review_path=self.reviewed_artifact(review_path, delivery))
        repo_move("gates-passed", gate_evidence_paths=[
            self.reviewed_artifact(self.evidence("gate.tests", source=self.cap(state.scope_paths(self.repo_scope))),
                                   delivery)])
        acceptance_proof = self.reviewed_artifact(
            self.evidence("fix.ac-1", source=self.cap(state.scope_paths(self.repo_scope))), delivery)
        assessment = self.save("carried-assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True, criteria=[{
                "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "fixture scenario checked", "evidence_paths": [acceptance_proof]}]))
        repo_move("verified", assessment_path=self.reviewed_artifact(assessment, delivery))
        completion = self.run / "completion.json"
        workflow.complete(self.contract, str(completion))
        certificate = state.load(completion)
        self.assertEqual("completed", certificate["status"])
        self.assertEqual(before["review_fix_count"],
                         certificate["repos"]["api"]["review_budget"]["historical_used_passes"])
        self.assertEqual(before["gate_fix_budget"]["current_used_attempts"],
                         certificate["repos"]["api"]["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual(workflow.sha(deliverable_file),
                         certificate["repos"]["api"]["deliverables"][0]["version"]["sha256"])
        self.assertEqual(predecessor_files, {path: path.read_bytes() for path in predecessor_files})
        self.assertEqual("untouched WIP\n", (self.repo / "unrelated-wip.txt").read_text())
        deliverable_file.write_text("modified after completion\n")
        with self.assertRaisesRegex(ValueError, "differs|changed|stale"):
            workflow.complete(self.contract, str(completion))

    def test_successor_audits_predecessor_with_scope_amendment(self):
        before = self.amended_predecessor(gate_fix=True)
        originals = {p: p.read_bytes() for p in self.run.rglob("*") if p.is_file()}
        predecessor = self.new_amendment_successor(before)
        for command, contract_path, flags in (
                ("validate-run", self.contract, ["--attempt-id", "successor"]),
                ("validate-history", predecessor, ["--repo", "api"])):
            with self.subTest(command=command):
                result = subprocess.run(["python3", "-I", "-B", str(SCRIPT), command,
                                         "--contract", contract_path, *flags], capture_output=True, text=True)
                self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(before, workflow.validate_history(predecessor, "api"))
        repo_continuity, slice_continuity = self.c["budget_continuity"]
        value = workflow.contract(self.contract)
        self.assertEqual((2, []), workflow.review_budget([], self.contract, value, "api"))
        self.assertEqual(slice_continuity, workflow.budget_continuity(value, "api", self.contract, "a"))
        self.assertEqual(1, slice_continuity["used_passes"])
        self.assertEqual(1, before["gate_fix_budget"]["current_used_attempts"])
        fixtures.LifecycleFixture.move(self, "initialized")
        successor_audit = workflow.validate_history(self.contract, "api")
        self.assertEqual(1, successor_audit["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual(1, successor_audit["gate_fix_budget"]["remaining_attempts"])
        self.assertNotEqual(before["history_sha256"], successor_audit["history_sha256"])

        for change, message in (
                ({"source_contract_path": self.contract}, "cycle/current run"),
                ({"source_history_sha256": "f" * 64}, "history SHA-256 mismatch")):
            with self.subTest(change=change):
                self.c["budget_continuity"][0] = {**repo_continuity, **change}
                self.save("contract.json", self.c)
                with self.assertRaisesRegex(ValueError, message):
                    workflow.contract(self.contract)
        self.c["budget_continuity"][0] = repo_continuity
        alias = self.run / "contract-alias.json"
        alias.symlink_to(predecessor)
        self.c["budget_continuity"].append({**slice_continuity, "slice_id": "b", "source_contract_path": str(alias)})
        self.c["successor_scopes"].append({"repo": "api", "slice_id": "b", "work_item": "work-1"})
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "Duplicate budget continuity source"):
            workflow.contract(self.contract)
        with self.assertRaisesRegex(ValueError, "Duplicate budget continuity source"):
            workflow.validate_history(self.contract, "api")
        self.c["budget_continuity"].pop()
        self.c["successor_scopes"].pop()
        self.save("contract.json", self.c)
        latest = Path(before["state_path"])
        latest.write_bytes(originals[latest] + b" ")
        with self.assertRaisesRegex(ValueError, "Continuity state seal mismatch"):
            workflow.contract(self.contract)
        latest.write_bytes(originals[latest])
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})

        run_group, parent = self.run.parent, self.contract
        self.c.pop("slice_schedules")
        fixtures.LifecycleFixture.new_budget_run(self, "third", predecessor=parent, run_group=run_group)
        self.c["budget_continuity"][0].update(used_passes=1)
        self.save("contract.json", self.c)
        fixtures.LifecycleFixture.move(self, "initialized")
        third_audit = workflow.validate_history(self.contract, "api")
        self.assertEqual(successor_audit["gate_fix_budget"], third_audit["gate_fix_budget"])
        self.assertEqual(before, workflow.validate_history(predecessor, "api"))
        unrelated = run_group.parent / ".fix-runs" / "unaccounted"
        unaccounted = {k: v for k, v in self.c.items() if k not in {"budget_continuity", "successor_scopes"}}
        unaccounted["run_id"] = unrelated.name
        other = unrelated / "contract.json"
        state.write_once(other, unaccounted)
        state.write_once(unrelated / "api/state-1.json", self.artifact(
            run_id=unrelated.name, status="initialized", sequence=1, artifact_hashes=workflow.seal_files([other])))
        self.assertEqual("valid", workflow.validate_history(other, "api")["status"])
        with self.assertRaisesRegex(ValueError, r"missing from budget continuity: .*unaccounted/contract.json"):
            workflow.contract(self.contract)

    def test_historical_amendment_prunes_excludes_before_reads(self):
        before = self.amended_predecessor()
        self.new_amendment_successor(before, read_excludes=["nested/private"])
        private = self.repo / "nested/private"
        private.mkdir(parents=True)
        protected_spellings = {private.parts, private.resolve().parts}
        tracked, untracked = private / "tracked", private / "untracked"
        tracked.write_text("synthetic tracked")
        subprocess.run(["git", "-C", str(self.repo), "add", str(tracked)], check=True)
        untracked.write_text("synthetic untracked")
        index = self.repo / ".git/index"
        stored_index = private / "index"
        real_lstat, real_scandir, real_listdir = Path.lstat, os.scandir, os.listdir
        real_stat = os.stat
        real_open = Path.open
        real_run = subprocess.run

        def reject_access(reader, path, *args, **kwargs):
            if isinstance(path, (str, Path)):
                parts = Path(os.path.abspath(path)).parts
                for protected in protected_spellings:
                    self.assertNotEqual(tuple(p.casefold() for p in parts[:len(protected)]),
                                        tuple(p.casefold() for p in protected), "access to excluded fixture")
            return reader(path, *args, **kwargs)

        def check_git(args, **kwargs):
            if "ls-files" in args:
                self.assertIn(":(top,literal)doc.txt", args)
                self.assertIn(":(top,exclude,literal)nested/private", args)
                self.assertNotIn(str(self.repo), args)
            return real_run(args, **kwargs)

        with patch.object(Path, "lstat", lambda p: reject_access(real_lstat, p)), \
                patch.object(os, "stat", lambda p, *a, **kw: reject_access(real_stat, p, *a, **kw)), \
                patch.object(Path, "open", lambda p, *a, **kw: reject_access(real_open, p, *a, **kw)), \
                patch.object(os, "scandir", lambda p: reject_access(real_scandir, p)), \
                patch.object(os, "listdir", lambda p: reject_access(real_listdir, p)), \
                patch.object(subprocess, "run", side_effect=check_git):
            with self.assertRaisesRegex(AssertionError, "access to excluded fixture"):
                tracked.read_bytes()
            with self.assertRaisesRegex(AssertionError, "access to excluded fixture"):
                os.scandir(private)
            self.assertEqual("passed", state.validate_run(self.contract, "clean", workflow)["status"])
            scope_policy = {**self.c, "read_excludes": {"api": ["doc.txt"]}}
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.budget_continuity(scope_policy, "api", self.contract)
            schedule_policy = {**self.c, "read_excludes": {"api": ["a.txt"]}}
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.checked_slice_schedule(schedule_policy, "api", self.schedule)
            for target in (tracked, private.parent):
                doc = self.repo / "doc.txt"
                original = doc.read_bytes()
                doc.unlink()
                doc.symlink_to(target)
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, "read_excludes"):
                    state.validate_run(self.contract, f"scope-{target.name}", workflow)
                doc.unlink()
                doc.write_bytes(original)
            # Git itself follows these pointers, so the helper must reject them before launching it.
            with patch.dict(os.environ, {"GIT_INDEX_FILE": str(stored_index)}):
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    state.validate_run(self.contract, "index-override", workflow)
        index.rename(stored_index)
        index.symlink_to(stored_index)
        with patch.object(subprocess, "run", side_effect=AssertionError("Git started")):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                state.validate_run(self.contract, "index-symlink", workflow)

    def test_historical_amendment_inherits_exclusions_from_nested_repository(self):
        before = self.amended_predecessor()
        self.new_amendment_successor(before)
        nested = self.repo / "nested"
        private = nested / "private"
        private.mkdir(parents=True)
        protected_spellings = {private, private.resolve()}
        synthetic = private / "doc.txt"
        synthetic.write_text("synthetic")
        doc = self.repo / "doc.txt"
        doc.unlink()
        doc.symlink_to(synthetic)
        value = {**self.c, "read_excludes": {"nested": ["private"]},
                 "repo_paths": {**self.c["repo_paths"], "nested": str(nested)}}
        real_lstat = Path.lstat

        def guarded_lstat(path):
            self.assertFalse(any(path.is_relative_to(p) for p in protected_spellings),
                             "access to the excluded nested repository path")
            return real_lstat(path)

        with patch.object(Path, "lstat", guarded_lstat):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.budget_continuity(value, "api", self.contract)

    def test_repo_recovery_after_both_slice_integration_fixes(self):
        self.start_repo_recovery()
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.authorize_repo_slice_repairs()
        self.repair_repo_slice("a")
        with self.assertRaisesRegex(ValueError, "stale: predecessor a was re-accepted"):
            self.repo_gate("dependency-stale.json")
        self.repair_repo_slice("b")
        self.prepare_repo_recovery(cite_source=True)
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(("needs-fix", False, ["api-1", "api-2"]),
                         (budget["latest_status"], budget["source_matches_state"], budget["open_finding_ids"]))
        self.assertIn("slice_repair_recovery_path", budget["next_step"])
        with self.assertRaisesRegex(ValueError, "use slice repair recovery"):
            self.repo_move("reviewed", review_path=self.repo_review(2))
        originals = {path: path.read_bytes() for path in self.run.rglob("*") if path.is_file()}
        recovered = self.recover_repo()
        self.assertEqual(("edited-unverified", 1, 0, 1), (recovered["status"], recovered["review_fix_count"],
                         recovered["gate_fix_count"], recovered["latest_review_round"]))
        self.assertEqual(self.repo_before["current_author_agent_id"], recovered["current_author_agent_id"])
        self.assertEqual(self.repo_before["slice_authors"], recovered["slice_authors"])
        self.assertNotIn("repair_phase_id", recovered)
        post_recovery = workflow.review_budget_status(self.contract, "api")
        self.assertTrue(post_recovery["source_matches_state"])
        self.assertEqual(["api-1", "api-2"], post_recovery["open_finding_ids"])
        with self.assertRaisesRegex(ValueError, "Illegal transition"):
            self.repo_move("reviewed", review_path=self.repo_review(2))
        with self.assertRaisesRegex(ValueError, "fresh repo pre-review"):
            self.repo_move("pre-review-passed",
                           pre_review_evidence_paths=self.slice_latest("b")[1]["pre_review_evidence_paths"])
        reviewed = self.close_recovered_review()
        self.assertEqual(2, reviewed["latest_review_round"])
        state.baseline(self.repo, self.base, "doc.txt")
        reviewed_path = workflow.history(self.run / "api")[-1][1]
        approved = self.save("scope-amendment.json", self.artifact(
            approved_by="user", user_authorization="approve additional documentation",
            approved_at=datetime.now(timezone.utc).isoformat(), reason="correct documentation for the repaired behavior",
            contract_sha256=workflow.sha(self.contract), schedule_sha256=workflow.sha(self.schedule),
            previous_state_path=str(reviewed_path), previous_state_sha256=workflow.sha(reviewed_path),
            author_agent_id=reviewed["current_author_agent_id"], before_manifest=reviewed["source_manifest"],
            before_manifest_sha256=workflow.sha(reviewed["source_manifest"]),
            slice_states=state.load(reviewed["slice_gate_path"])["slices"], paths=["doc.txt"]))
        phase = fixtures.LifecycleFixture.repair_pair(self, "approved-plan-gap")
        (self.repo / "doc.txt").write_text("documentation after\n")
        expanded = self.save("updated-scope.json", ["a.txt", "b.txt", "doc.txt"])
        gate, source = self.repo_gate("amended-recovery-gate.json", expanded, approved)
        self.repo_move("edited-unverified", scope=expanded, source_manifest=source, action="plan-gap",
                       scope_amendment_path=approved, slice_gate_path=gate, repair_phase_id=phase)
        self.repo_move("pre-review-passed", scope=expanded, pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.repo_capture(expanded))])
        self.repo_move("reviewed", scope=expanded, review_path=self.repo_review(3, scope=expanded))
        self.repo_move("gates-passed", scope=expanded, gate_evidence_paths=[
            self.evidence("gate.tests", source=self.repo_capture(expanded))])
        assessment = self.save("recovery-assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario checked",
                       "evidence_paths": [self.evidence("fix.ac-1", source=self.repo_capture(expanded))]}]))
        self.repo_move("verified", scope=expanded, assessment_path=assessment)
        certificate = self.run / "completion.json"
        workflow.complete(self.contract, certificate)
        self.assertEqual(2, state.load(certificate)["repos"]["api"]["review_budget"]["used_passes"])
        self.assertEqual({path: path.read_bytes() for path in originals}, originals)
        self.dependency.write_text("dependency v2 after run\n")
        (self.repo / "a.txt").unlink()
        history = workflow.validate_history(self.contract, "api")
        self.assertEqual(("verified", 2), (history["latest_status"], history["review_fix_count"]))

    def test_recovery_refuses_substituted_or_stale_checkpoint_gate_and_budget_fields(self):
        self.start_repo_recovery()
        self.authorize_repo_slice_repairs()
        self.repair_repo_slice("a")
        self.repair_repo_slice("b")
        self.prepare_repo_recovery()
        clone = self.save("unconsumed-checkpoint.json", state.load(self.checkpoints["a"]))
        changed_checkpoint = copy.deepcopy(self.recovery)
        changed_checkpoint["slices"]["a"]["checkpoint"] = self.reference(clone)
        missing = copy.deepcopy(self.recovery)
        del missing["finding_slices"]["api-2"]
        gate = state.load(self.recovery["slice_gate"]["path"])
        bad_gate = self.save("substituted-gate.json", {**gate, "slice_authors": {"a": "fake", "b": "author-b"}})
        gate_bad_hash = {**self.recovery["slice_gate"], "sha256": "wrong"}
        for label, body, message in (
                ("checkpoint", changed_checkpoint, "does not seal the supplied checkpoint"),
                ("stale-checkpoint", {**self.recovery, "slices": {
                    **self.recovery["slices"], "a": {**self.recovery["slices"]["a"],
                                                     "checkpoint": self.reference(self.checkpoints["b"])}}},
                 "checkpoint is stale"),
                ("gate-hash", {**self.recovery, "slice_gate": gate_bad_hash}, "slice_gate hash mismatch"),
                ("gate", {**self.recovery, "slice_gate": self.reference(bad_gate)}, "differs from current acceptance"),
                ("old-gate", {**self.recovery, "slice_gate": self.reference(self.old_gate_path)}, "Slice gate is stale"),
                ("findings", missing, "bind each applied finding")):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, message):
                self.recover_repo(slice_repair_recovery_path=self.save(f"invalid-recovery-{label}.json", body))
        for key in ("review_fix_count", "review_fix_limit", "gate_fix_count", "latest_review_round"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "certified lifecycle|override lifecycle"):
                self.recover_repo(**{key: 0})
        self.authorize_repo_slice_repairs(edit_paths={}, recertify=("b",))
        self.repair_repo_slice("b", mode="dependency-recheck", finish=False)
        with self.assertRaisesRegex(ValueError, "Slice not accepted: b"):
            self.recover_repo()
        self.move_slice("b", "reviewed", ["b.txt"], review_path=self.slice_review("b", ["b.txt"], 3))
        self.move_slice("b", "accepted", ["b.txt"])
        with self.assertRaisesRegex(ValueError, "differs from current acceptance"):
            self.recover_repo()
        self.assertEqual(self.repo_before_path, workflow.history(self.run / "api")[-1][1])

    def test_recovery_refuses_unconfirmed_and_foreign_source_and_changed_dependency(self):
        self.start_repo_recovery()
        self.authorize_repo_slice_repairs()
        self.repair_repo_slice("b", checkpointed=False)
        self.prepare_repo_recovery(edited=("b",))
        with self.assertRaisesRegex(ValueError, "bind every reaccepted slice"):
            self.recover_repo()
        candidate_checkpoint = self.save("unrecorded-checkpoint.json", self.artifact(
            previous_state_path=str(self.original_slices["b"]), authorization_path=self.repo_integration_auth))
        unconfirmed = self.save("unconfirmed-recovery.json", {**self.recovery, "slices": {"b": {
            "previous_state": self.reference(self.original_slices["b"]), "checkpoint": self.reference(candidate_checkpoint),
            "accepted_state": self.reference(self.slice_latest("b")[0])}}})
        with self.assertRaisesRegex(ValueError, "does not seal the supplied checkpoint"):
            self.recover_repo(slice_repair_recovery_path=unconfirmed)
        for path, message in ((self.repo / "source.txt", "outside repo scope"),
                              (self.dependency, "frozen dependencies"),
                              (self.repo / "b.txt", "stale: b.txt changed after acceptance")):
            original = path.read_bytes()
            with self.subTest(path=path):
                path.write_text("unaccepted changes\n")
                source = self.repo_capture()
                gate = state.load(self.recovery["slice_gate"]["path"])
                gate["source_fingerprint"] = state.load(source)["fingerprint"]
                gate["artifact_hashes"].update(workflow.seal_files([source]))
                candidate = self.save(f"gate-{path.name}.json", gate)
                recovery = self.save(f"recovery-{path.name}.json",
                                     {**self.recovery, "slice_gate": self.reference(candidate)})
                with self.assertRaisesRegex(ValueError, message):
                    self.recover_repo(source_manifest=source, slice_repair_recovery_path=recovery)
                path.write_bytes(original)
        self.assertEqual(self.repo_before_path, workflow.history(self.run / "api")[-1][1])

    def test_recovery_at_cap_requires_a_bound_grant_and_counts_one_pass(self):
        self.start_repo_recovery(used_passes=3)
        self.authorize_repo_slice_repairs()
        self.repair_repo_slice("a")
        self.repair_repo_slice("b")
        self.prepare_repo_recovery()
        self.assertIn("user-approved budget grant", workflow.review_budget_status(self.contract, "api")["next_step"])
        with self.assertRaisesRegex(ValueError, "budget exhausted"):
            self.recover_repo()
        original = self.repo_before_path.read_bytes()
        self.repo_before_path.write_text(json.dumps({**self.repo_before, "review_fix_count": 0}))
        with self.assertRaisesRegex(ValueError, "counter is not derived"):
            self.recover_repo()
        self.repo_before_path.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "grant must bind the recovery"):
            self.recover_repo(budget_grant_path=self.recovery_grant(slice_repair_recovery_sha256="wrong"))
        grant = self.recovery_grant()
        recovered = self.recover_repo(budget_grant_path=grant)
        self.assertEqual((4, 4, 4), (recovered["review_fix_count"], recovered["review_fix_limit"],
                                     recovered["latest_review_round"]))
        with self.assertRaisesRegex(ValueError, "requires needs-fix"):
            self.recover_repo(budget_grant_path=grant)
        history = workflow.validate_history(self.contract, "api")
        self.assertEqual((4, 4, 1), (history["review_fix_count"], history["review_fix_limit"],
                                     history["granted_additional_passes"]))
        self.close_recovered_review()
        self.authorize_repo_slice_repairs(edit_paths={}, recertify=("b",))
        self.repair_repo_slice("b", mode="dependency-recheck")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_recovery_includes_read_only_reacceptance_and_keeps_the_remaining_finding_open(self):
        self.start_repo_recovery()
        self.authorize_repo_slice_repairs(edit_paths={"a": ["a.txt"]}, recertify=("b",))
        self.repair_repo_slice("a")
        self.repair_repo_slice("b", mode="dependency-recheck")
        self.prepare_repo_recovery(edited=("a",))
        recovered = self.recover_repo()
        result = state.load(recovered["applied_path"])
        self.assertEqual(["api-1"], [item["id"] for item in result["applied"]])
        self.assertEqual(["api-2"], [item["id"] for item in result["skipped"]])
        self.repo_move("pre-review-passed", pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.repo_capture())])
        dispositions = [{"id": "api-1", "status": "resolved", "reason": "rechecked against whole-source behavior",
                         "evidence_paths": [self.evidence("api-1", "static", source=self.repo_capture(),
                                                          producer="reviewer")]}]
        self.repo_move("needs-fix", review_path=self.repo_review(
            2, findings=[{**self.findings[1], "status": "recurring"}], dispositions=dispositions))
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual((1, ["api-2"]), (budget["used_passes"], budget["open_finding_ids"]))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


if __name__ == "__main__":
    unittest.main()
