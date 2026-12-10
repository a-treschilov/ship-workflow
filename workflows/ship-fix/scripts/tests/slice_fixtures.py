"""Slice lifecycle, parallel batch and predecessor provenance scenarios."""

import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import lifecycle_fixtures as fixtures

SCRIPT = fixtures.SCRIPT
workflow = fixtures.workflow
state = fixtures.state


class SliceLifecycleFixture:
    """Sequential slice lifecycle: own review budget, ownership, staleness, gate before the repo lifecycle."""

    save, capture, artifact, evidence = (fixtures.LifecycleFixture.save, fixtures.LifecycleFixture.capture,
                                         fixtures.LifecycleFixture.artifact, fixtures.LifecycleFixture.evidence)
    slice_item = fixtures.LifecycleFixture.slice_item
    build_schedule = fixtures.LifecycleFixture.schedule

    def setUp(self):
        fixtures.LifecycleFixture.setUp(self, "plans/.fix-runs/run-1")
        for name in ("a.txt", "b.txt"):
            (self.repo / name).write_text(name[0] + "0\n")
            state.baseline(self.repo, self.base, name)
        self.c["workflow"] = "fix"
        self.edits = 0
        item = lambda i, scope, deps: {
            "id": i, "title": i, "contributions": [{"criterion_id": "fix.ac-1", "part": "part " + i}],
            "write_scope": [scope], "depends_on": deps, "interfaces": [], "targeted_checks": [],
            "resources": [], "parallel_allowed": False}
        data = {"schema_version": 2, "run_id": "run-1", "repo": "api", "approved": True, "approved_by": "user",
                "approved_at": "2026-10-16T00:00:00Z", "cross_slice_criteria": ["fix.ac-1"],
                "slices": [item("a", "a.txt", []), item("b", "b.txt", ["a"])]}
        self.schedule = self.save("slices-approved.json", data)
        self.c["slice_schedules"] = {"api": {"path": self.schedule, "sha256": workflow.sha(self.schedule)}}
        self.save("contract.json", self.c)
        self.repo_scope = self.save("repo-scope.json", ["a.txt", "b.txt"])
        self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial.json")
        self.bases = {"a": self.cap(["a.txt"], "base-a.json"), "b": self.cap(["b.txt"], "base-b.json")}

    def cap(self, touched, name=None):
        self.counter += 1
        return self.save(name or f"cap-{self.counter}.json", state.capture(self.repo, touched))

    def move_slice(self, slice_id, status, touched, **kwargs):
        directory = self.run / "api" / "slices" / slice_id
        events = workflow.history(directory) if directory.is_dir() else []
        self.counter += 1
        request = self.save(f"slice-request-{self.counter}.json", {
            "status": status, "source_manifest": self.cap(touched), "base_manifest": self.bases[slice_id],
            "touched": touched, **kwargs})
        return workflow.slice_transition(self.contract, "api", slice_id, self.schedule, request,
                                         str(directory / f"state-{len(events) + 1}.json"))

    def slice_matrix(self, slice_id):
        return self.save(f"matrix-{slice_id}.json", self.artifact(rows=[{
            "criterion_id": "fix.ac-1", "part": "part " + slice_id, "assertion": "part asserted",
            "status": "unverified", "reason": "proved at whole-criterion acceptance", "evidence_paths": []}]))

    def slice_review(self, slice_id, touched, round_number, findings=None, dispositions=None, source=None):
        fingerprint = (state.load(source) if source else state.capture(self.repo, touched))["fingerprint"]
        result = self.artifact(round=round_number, source_fingerprint=fingerprint, accepted=True,
            coverage={"read": touched, "skipped": [], "mandatory_passes": [
                {"id": "logic", "status": "inspected", "reason": "checked", "sites": touched},
                {"id": "wiring", "status": "not-applicable", "reason": "no constructors", "sites": []}]},
            findings=findings or [], dispositions=dispositions or [])
        self.counter += 1
        return self.save(f"slice-review-{self.counter}.json", result)

    def accept(self, slice_id, filename, author="author-", **kwargs):
        touched = [filename]
        (self.repo / filename).write_text(filename[0] + "1\n")
        self.move_slice(slice_id, "implemented", touched, author_agent_id=author + slice_id,
                        matrix_path=self.slice_matrix(slice_id), **kwargs)
        self.move_slice(slice_id, "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        self.move_slice(slice_id, "reviewed", touched, review_path=self.slice_review(slice_id, touched, 1))
        return self.move_slice(slice_id, "accepted", touched)

    def gate(self, name="gate.json"):
        out = self.run / name
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                            self.cap(["a.txt", "b.txt"]), str(out))
        return str(out)

    def assert_slice_only_blocked_source_is_rejected(self, content):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        self.accept("a", "a.txt")
        (self.repo / "a.txt").write_text(content)
        self.move_slice("a", "blocked", ["a.txt"], reason="Source changed outside a recorded repair")
        audit = workflow.audit_slice_history(self.contract, "api", "a", strict=True)
        decision = self.save("slice-only-decision.json", {"decision": "continue"})
        item = {"repo": "api", "slice_id": "a", "source_slice_id": "a", "work_item": "work-1",
                "approved_by": "user", "user_authorization": "continue", "reason": "same work",
                "approved_at": "2026-01-01T00:00:00Z", "used_passes": audit["review_fix_count"],
                "effective_limit": audit["review_fix_limit"], "source_contract_path": self.contract,
                "source_contract_sha256": workflow.sha(self.contract), "source_state_path": audit["state_path"],
                "source_state_sha256": audit["state_sha256"], "source_history_sha256": audit["history_sha256"],
                "decision_path": decision, "decision_sha256": workflow.sha(decision)}
        successor = self.run.parent / "successor"
        successor.mkdir()
        value = {**self.c, "run_id": successor.name, "budget_continuity": [item],
                 "original_review_base": {"repo": "api", "initial_manifest": self.bases["a"],
                                          "first_touch_baseline": str(self.base)}}
        with self.assertRaisesRegex(ValueError, "Slice-only predecessor has unrecorded changes: a"):
            workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"], str(self.base))

    def replacement_with_partial_slice_repairs(self, extra_unrecorded=False, missing_evidence=False,
                                              completed_repair=False, partial_rotation=False, intervening_wip=False,
                                              finish_slice_only=False):
        schedule = state.load(self.schedule)
        schedule["slices"][0]["write_scope"] = ["a*"]
        self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        if partial_rotation:
            self.c["author_rotation"] = "capsule"
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        if finish_slice_only:
            for command in (["init", "-q"], ["add", "-A"],
                            ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
                subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
            self.bases = {"a": self.cap(["a.txt"]), "b": self.cap(["b.txt"])}
        self.accept("a", "a.txt")
        touched = ["a.txt"]
        self.move_slice("a", "edited-unverified", touched, action="integration-fix", author_agent_id="author-a")
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong", "recommendation": "fix",
                   "failure_scenario": "x", "verification_expectation": "assert", "criterion_ids": [],
                   "verification_kind": "static"}
        self.move_slice("a", "needs-fix", touched, review_path=self.slice_review("a", touched, 2, [finding]))
        if extra_unrecorded:
            (self.repo / "additional.txt").write_text("existing unrecorded source\n")
        previous_path, previous = workflow.history(self.run / "api/slices/a")[-1][1:]
        fields = {"phase": "review-fix", "repo": "api", "slice_id": "a", "action": "review-fix",
                  "agent_id": previous["author_agent_id"], "round": previous["latest_review_round"],
                  "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path)}
        first = "slice-interrupted"
        repair_author = "fresh-author" if partial_rotation else "author-a"
        first_fields = dict(fields)
        if partial_rotation:
            capsule_source = self.save("slice-partial-capsule-manifest.json", state.load(previous["source_manifest"]))
            capsule = self.save("slice-partial-capsule.json", self.artifact(
                slice_id="a", written_by="author-a", source_fingerprint=previous["source_fingerprint"],
                manifest_path=capsule_source))
            first_fields["capsule_path"] = capsule
        if not finish_slice_only:
            with patch.object(workflow, "slice_capture_paths", side_effect=[["a.txt"], ["a.txt", "added.txt"]]):
                with self.assertRaisesRegex(ValueError, "scope changed during capture"):
                    workflow.phase_from_flags(self.contract, str(self.run / f"telemetry/{first}-start.json"),
                                              phase_id=first, event="phase-start", **first_fields)
        self.assertFalse((self.run / f"telemetry/{first}-start.json").exists())
        workflow.phase_from_flags(self.contract, str(self.run / f"telemetry/{first}-start.json"),
                                  phase_id=first, event="phase-start", **first_fields)
        (self.repo / "a.txt").write_text("partial repair\n")
        checkpoint = self.save("slice-partial-checkpoint.json", self.artifact(
            kind="ship-partial-repair-checkpoint-v1", slice_id="a", phase_id=first,
            author_agent_id=repair_author, previous_state_sha256=workflow.sha(previous_path),
            start_sha256=workflow.sha(self.run / f"telemetry/{first}-start.json"),
            at=datetime.now(timezone.utc).isoformat(),
            source_fingerprint=state.capture(self.repo, touched)["fingerprint"], status="interrupted",
            completed=["another-finding"] if completed_repair else [],
            unfinished=[{"id": "unrelated" if missing_evidence else "api-1",
                         "reason": "Repair stopped before verification"}]))
        workflow.phase_from_flags(self.contract, str(self.run / f"telemetry/{first}-end.json"),
                                  phase_id=first, event="phase-end", status="interrupted", end_reason="api-error",
                                  checkpoint_path=checkpoint, **{**first_fields, "agent_id": repair_author})
        second = "slice-retry-partial"
        first_start = self.run / f"telemetry/{first}-start.json"
        first_end = self.run / f"telemetry/{first}-end.json"
        recovery = self.save("slice-partial-recovery.json", self.artifact(
            kind="ship-partial-repair-recovery-v1", slice_id="a", action="review-fix", phase_id=first,
            start_sha256=workflow.sha(first_start), end_sha256=workflow.sha(first_end),
            before_fingerprint=state.load(first_start)["repair_source"]["manifest"]["fingerprint"],
            partial_fingerprint=state.load(first_end)["repair_source"]["manifest"]["fingerprint"],
            author_agent_id=repair_author, retry_phase_id=second, at=datetime.now(timezone.utc).isoformat(),
            changed_paths=["a.txt"], finding_ids=["api-1"], remaining_work="Complete and verify the finding"))
        workflow.phase_from_record(self.contract, {**fields, "phase_id": second, "event": "phase-start",
                                   "at": datetime.now(timezone.utc).isoformat(), "repair_recovery_path": recovery},
                                   str(self.run / f"telemetry/{second}-start.json"))
        (self.repo / "a.txt").write_text("further partial repair\n")
        second_checkpoint = self.save("slice-partial-checkpoint-2.json", self.artifact(
            kind="ship-partial-repair-checkpoint-v1", slice_id="a", phase_id=second,
            author_agent_id="author-a", previous_state_sha256=workflow.sha(previous_path),
            start_sha256=workflow.sha(self.run / f"telemetry/{second}-start.json"),
            at=datetime.now(timezone.utc).isoformat(),
            source_fingerprint=state.capture(self.repo, touched)["fingerprint"], status="failed",
            completed=[],
            unfinished=[{"id": "api-1", "reason": "Verification still pending"}]))
        workflow.phase_from_flags(self.contract, str(self.run / f"telemetry/{second}-end.json"),
                                  phase_id=second, event="phase-end", status="failed", end_reason="api-error",
                                  checkpoint_path=second_checkpoint, **fields)
        third = "slice-retry-final"
        second_start = self.run / f"telemetry/{second}-start.json"
        second_end = self.run / f"telemetry/{second}-end.json"
        second_recovery = self.save("slice-partial-recovery-2.json", self.artifact(
            kind="ship-partial-repair-recovery-v1", slice_id="a", action="review-fix", phase_id=second,
            start_sha256=workflow.sha(second_start), end_sha256=workflow.sha(second_end),
            before_fingerprint=state.load(second_start)["repair_source"]["manifest"]["fingerprint"],
            partial_fingerprint=state.load(second_end)["repair_source"]["manifest"]["fingerprint"],
            author_agent_id="author-a", retry_phase_id=third, at=datetime.now(timezone.utc).isoformat(),
            changed_paths=["a.txt"], finding_ids=["api-1"], remaining_work="Verify the finding"))
        workflow.phase_from_record(self.contract, {**fields, "phase_id": third, "event": "phase-start",
                                   "at": datetime.now(timezone.utc).isoformat(),
                                   "repair_recovery_path": second_recovery},
                                   str(self.run / f"telemetry/{third}-start.json"))
        (self.repo / "a.txt").write_text("completed repair\n")
        workflow.phase_from_flags(self.contract, str(self.run / f"telemetry/{third}-end.json"),
                                  phase_id=third, event="phase-end", status="passed", **fields)
        proof = self.evidence("api-1", kind="static", source=self.cap(touched))
        applied = self.save("slice-fix-applied.json", self.artifact(round=2, applied=[{
            "id": "api-1", "verified": "repaired behavior checked", "verification_kind": "static",
            "evidence_paths": [proof]}], failed=[], skipped=[]))
        self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied,
                        repair_phase_id=third)
        self.assertFalse(workflow.history(self.run / "api"))
        actual = self.contract
        audited = workflow.audit_slice_history(actual, "api", "a")
        group = self.run.parent
        setup, successor = group / "setup", group / "successor"
        setup.mkdir()
        (successor / "inputs").mkdir(parents=True)
        for run in (setup, successor):
            (run / "run.json").write_text(json.dumps({"schema_version": 2, "run_id": run.name,
                                                       "workflow": "fix", "repos": ["api"]}))
        old = {**self.c, "run_id": "setup"}
        old.pop("slice_schedules")
        old_contract = setup / "contract.json"
        old_contract.write_text(json.dumps(old))
        with self.assertRaisesRegex(ValueError, "missing from budget continuity"):
            state.validate_run(str(old_contract), "first", workflow)
        schedule = state.load(self.schedule)
        schedule["run_id"] = "successor"
        schedule_path = successor / "slices-approved.json"
        schedule_path.write_text(json.dumps(schedule))
        decision = successor / "inputs/decision.json"
        decision.write_text(json.dumps({"decision": "continue"}))
        item = {"repo": "api", "slice_id": "a", "source_slice_id": "a", "work_item": "work-1",
                "approved_by": "user", "user_authorization": "continue", "reason": "same work",
                "approved_at": "2026-01-01T00:00:00Z", "used_passes": 1, "effective_limit": 3,
                "source_contract_path": actual, "source_contract_sha256": workflow.sha(actual),
                "source_state_path": audited["state_path"], "source_state_sha256": audited["state_sha256"],
                "source_history_sha256": audited["history_sha256"], "decision_path": str(decision),
                "decision_sha256": workflow.sha(decision)}
        new = {**old, "run_id": "successor", "budget_continuity": [item],
               "successor_scopes": [{"repo": "api", "slice_id": "a", "work_item": "work-1"}],
               "original_review_base": {"repo": "api", "initial_manifest": self.bases["a"],
                                        "first_touch_baseline": str(self.base)},
               "slice_schedules": {"api": {"path": str(schedule_path), "sha256": workflow.sha(schedule_path)}}}
        draft = successor / "inputs/replacement-contract.json"
        missing_history = {**new, "budget_continuity": [], "successor_scopes": []}
        missing_history.pop("original_review_base")
        draft.write_text(json.dumps(missing_history))
        with self.assertRaisesRegex(ValueError, "missing from budget continuity"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        self.assertFalse((setup / "setup-replacement.json").exists())
        draft.write_text(json.dumps(new))
        if extra_unrecorded:
            with self.assertRaisesRegex(ValueError, "differs from predecessor source"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
            self.assertFalse((setup / "setup-replacement.json").exists())
            return
        if missing_evidence or completed_repair:
            with self.assertRaisesRegex(ValueError, "checkpoint does not establish unfinished findings"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
            self.assertFalse((setup / "setup-replacement.json").exists())
            return
        boundary = Path(actual).parent / f"telemetry/{first}-end.json"
        original_boundary = boundary.read_bytes()
        boundary.unlink()
        with self.assertRaises((ValueError, OSError)):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        boundary.write_bytes(original_boundary)
        self.assertFalse((setup / "setup-replacement.json").exists())
        recovery_path = Path(recovery)
        original_recovery = recovery_path.read_bytes()
        recovery_path.unlink()
        with self.assertRaises((ValueError, OSError)):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        recovery_path.write_bytes(original_recovery)
        for changes in ({"partial_fingerprint": "0" * 64}, {"finding_ids": ["unrelated"]},
                        {"retry_phase_id": "other"}, {"changed_paths": ["b.txt"]}):
            recovery_path.write_text(json.dumps({**json.loads(original_recovery), **changes}))
            with self.subTest(changes=changes), self.assertRaises((ValueError, OSError)):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        recovery_path.write_bytes(original_recovery)
        checkpoint_path = Path(checkpoint)
        original_checkpoint = checkpoint_path.read_bytes()
        checkpoint_path.unlink()
        with self.assertRaises((ValueError, OSError)):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        checkpoint_path.write_bytes(original_checkpoint)
        first_start = Path(actual).parent / f"telemetry/{first}-start.json"
        start_bytes = first_start.read_bytes()
        start_record = json.loads(start_bytes)
        start_record["repair_source"]["manifest"]["files"]["a.txt"]["sha256"] = "0" * 64
        first_start.write_text(json.dumps(start_record))
        with self.assertRaises((ValueError, OSError)):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        first_start.write_bytes(start_bytes)
        if partial_rotation:
            manifest_path = Path(capsule_source)
            manifest_bytes = manifest_path.read_bytes()
            manifest_path.write_bytes(manifest_bytes + b" ")
            with self.assertRaisesRegex(ValueError, "invalid author handoff"):
                workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
            manifest_path.write_bytes(manifest_bytes)
        without_base = dict(new)
        without_base.pop("original_review_base")
        draft.write_text(json.dumps(without_base))
        with self.assertRaisesRegex(ValueError, "Slice-only predecessor .* requiring original_review_base"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        self.assertFalse((Path(actual).parent / "api/successor-reservation.json").exists())
        altered = copy.deepcopy(new)
        altered["original_review_base"]["initial_manifest"] = state.load(audited["state_path"])["source_manifest"]
        draft.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError, "earliest slice base"):
            workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        draft.write_text(json.dumps(new))
        with self.assertRaisesRegex(ValueError, "Review omits predecessor changes"):
            workflow.slice_only_review_base(new, "api", successor / "contract.json", [], str(self.base))
        actual_source = (self.repo / "a.txt").read_text()
        (self.repo / "a.txt").write_text("unattributed WIP\n")
        wip_start = state.capture(self.repo, ["a.txt"])
        (self.repo / "a.txt").write_text(actual_source)
        with self.assertRaisesRegex(ValueError, "Successor startup differs from slice history"):
            workflow.slice_only_review_base(new, "api", successor / "contract.json", ["a.txt"], str(self.base),
                                            startup=wip_start)
        workflow.replace_setup(str(old_contract), str(draft), "Correct the scope", bootstrap_policy=())
        value = workflow.contract(successor / "contract.json")
        self.assertEqual(item, workflow.budget_continuity(value, "api", successor / "contract.json", "a"))
        self.run = successor
        self.contract = str(successor / "contract.json")
        self.c = state.load(self.contract)
        self.schedule = str(schedule_path)
        if finish_slice_only:
            state.validate_run(self.contract, "slice-only-successor", workflow)
            self.complete_slice_only_successor(new["original_review_base"]["first_touch_baseline"])
            return
        self.base = successor / "api/baselines"
        if intervening_wip:
            (self.repo / "a.txt").write_text("unattributed change between generations\n")
        state.baseline(self.repo, self.base, "a.txt")
        source_before_wip = (self.repo / "a.txt").read_text()
        (self.repo / "a.txt").write_text("unattributed WIP between runs\n")
        self.bases = {"a": self.cap(["a.txt"], "wip-base.json")}
        (self.repo / "a.txt").write_text("a1\n")
        with self.assertRaisesRegex(ValueError, "Successor startup differs from slice history"):
            self.move_slice("a", "implemented", ["a.txt"], author_agent_id="author-a",
                            matrix_path=self.slice_matrix("a"))
        (self.repo / "a.txt").write_text(source_before_wip)
        self.bases = {"a": self.cap(["a.txt"], "next-base.json")}
        if intervening_wip:
            # Reproduce a predecessor written by a helper that did not check handoff provenance.
            with patch.object(workflow, "slice_only_review_base", return_value=([], {"a.txt": "a"}, {"a.txt"})):
                self.accept("a", "a.txt")
        else:
            self.accept("a", "a.txt")
        next_audit = workflow.audit_slice_history(self.contract, "api", "a", strict=True)
        next_run = group / "next"
        next_run.mkdir()
        next_schedule = dict(schedule, run_id="next")
        next_schedule_path = next_run / "slices-approved.json"
        next_schedule_path.write_text(json.dumps(next_schedule))
        next_decision = next_run / "decision.json"
        next_decision.write_text(json.dumps({"decision": "continue"}))
        next_item = {**item, "source_contract_path": self.contract, "source_contract_sha256": workflow.sha(self.contract),
                     "source_state_path": next_audit["state_path"], "source_state_sha256": next_audit["state_sha256"],
                     "source_history_sha256": next_audit["history_sha256"], "decision_path": str(next_decision),
                     "decision_sha256": workflow.sha(next_decision)}
        next_contract = {**new, "run_id": "next", "budget_continuity": [next_item],
                         "slice_schedules": {"api": {"path": str(next_schedule_path), "sha256": workflow.sha(next_schedule_path)}}}
        next_path = next_run / "contract.json"
        next_path.write_text(json.dumps(next_contract))
        if intervening_wip:
            with self.assertRaisesRegex(ValueError, "Slice-only predecessor source differs at handoff"):
                workflow.contract(next_path)
            return
        workflow.contract(next_path)
        reservation = Path(actual).parent / "api/successor-reservation.json"
        reservation.unlink()
        with self.assertRaisesRegex(ValueError, "reservation is missing"):
            workflow.audit_slice_history(self.contract, "api", "a", strict=True)
        with self.assertRaisesRegex(ValueError, "reservation is missing"):
            workflow.contract(next_path)

    def complete_slice_only_successor(self, baseline):
        self.base = Path(baseline)
        self.repo_scope = self.save("slice-only-repo-scope.json", ["a.txt", "b.txt"])
        (self.repo / "unrelated-wip.txt").write_text("untouched WIP\n")
        self.initial_repo = self.cap(["a.txt", "b.txt"], "slice-only-start.json")
        self.bases = {"a": self.cap(["a.txt"]), "b": self.cap(["b.txt"])}
        def repo_move(status, **fields):
            events = workflow.history(self.run / "api")
            self.counter += 1
            request = self.save(f"slice-only-request-{self.counter}.json", {
                "status": status, "source_manifest": self.cap(state.scope_paths(self.repo_scope)),
                "scope_path": self.repo_scope, "baseline_dir": str(self.base), **fields})
            return workflow.transition(self.contract, "api", request,
                                       str(self.run / "api" / f"state-{len(events) + 1}.json"))
        repo_move("initialized")
        preflight = self.save("slice-only-preflight.json", self.artifact(status="passed", evidence_paths=[
            self.evidence("env.runtime", "static", source=self.initial_repo)]))
        repo_move("ready", preflight_path=preflight)
        self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        self.accept("b", "b.txt")
        gate = self.run / "slice-only-gate.json"
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                            self.cap(state.scope_paths(self.repo_scope)), str(gate))
        matrix = self.save("slice-only-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "both slices", "assertion": "pending",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        repo_move("implemented", matrix_path=matrix, slice_gate_path=str(gate),
                  slice_authors={"a": "author-a", "b": "author-b"})
        repo_move("pre-review-passed", matrix_path=matrix, pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.cap(state.scope_paths(self.repo_scope)))])
        packet = self.run / "slice-only-review-packet"
        workflow.packet(self.contract, "api", self.repo_scope, str(self.base), str(packet))
        review_path = self.slice_review("a", state.scope_paths(self.repo_scope), 1)
        review = state.load(review_path)
        review["packet_path"] = str(packet / "index.json")
        review["packet_sha256"] = workflow.sha(review["packet_path"])
        Path(review_path).write_text(json.dumps(review))
        repo_move("reviewed", review_path=review_path)
        repo_move("gates-passed", gate_evidence_paths=[
            self.evidence("gate.tests", source=self.cap(state.scope_paths(self.repo_scope)))])
        assessment = self.save("slice-only-assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True, criteria=[{
                "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "fixture checked", "evidence_paths": [
                    self.evidence("fix.ac-1", source=self.cap(state.scope_paths(self.repo_scope)))]}]))
        repo_move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertEqual("completed", state.load(self.run / "completion.json")["status"])
        self.assertEqual("untouched WIP\n", (self.repo / "unrelated-wip.txt").read_text())

    def reviewed_artifact(self, path, manifest_path):
        record = state.load(path)
        record["deliverable_binding"] = workflow.artifact_reference(manifest_path)
        if "artifact_paths" in record:
            record["artifact_paths"].append(manifest_path)
            record["artifact_hashes"][manifest_path] = workflow.sha(manifest_path)
        return self.save(Path(path).name, record)

    def whole_repo_move(self, status, **kwargs):
        events = workflow.history(self.run / "api")
        self.counter += 1
        request = self.save(f"repo-request-{self.counter}.json", {
            "status": status, "source_manifest": self.cap(["a.txt", "b.txt"]),
            "scope_path": self.repo_scope, "baseline_dir": str(self.base), **kwargs})
        return workflow.transition(self.contract, "api", request, str(self.run / "api" / f"state-{len(events) + 1}.json"))

    def integration_fixture(self, edit_b=False):
        from datetime import datetime, timezone
        schedule = state.load(self.schedule)
        schedule["slices"].append(self.slice_item("c", ["c.txt"], depends_on=["b"],
            contributions=[{"criterion_id": "fix.ac-1", "part": "part c"}]))
        self.schedule = self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        for command in (["init", "-q"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
        self.bases["a"] = self.cap(["a.txt"])
        self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        a_state = workflow.history(self.run / "api/slices/a")[-1][1]
        self.accept("b", "b.txt", predecessor_states={"a": {"path": str(a_state), "sha256": workflow.sha(a_state)}})
        state.baseline(self.repo, self.base, "c.txt")
        (self.repo / "c.txt").write_text("partial c\n")
        start = self.cap(["a.txt", "b.txt", "c.txt"])
        starting = {}
        for identifier in ("a", "b"):
            event = workflow.history(self.run / "api/slices" / identifier)[-1]
            starting[identifier] = {"state_path": str(event[1]), "state_sha256": workflow.sha(event[1]),
                                    "author_agent_id": event[2]["author_agent_id"]}
        self.integration_auth = self.save("alignment/authorization.json", self.artifact(
            user_authorization="User approves limited alignment and dependency recertification",
            approved_at=datetime.now(timezone.utc).isoformat(), contract_sha256=workflow.sha(self.contract),
            schedule_sha256=workflow.sha(self.schedule), starting_slices=starting,
            start_manifest_path=start, start_manifest_sha256=workflow.sha(start),
            partial_slices={"c": ["c.txt"]},
            edit_paths={"a": ["a.txt"], **({"b": ["b.txt"]} if edit_b else {})}, recertify_slices=["b"]))

    def integration_request(self, identifier, mode="repair"):
        from datetime import datetime, timezone
        event = workflow.history(self.run / "api/slices" / identifier)[-1]
        start = self.cap(["a.txt", "b.txt", "c.txt"])
        bindings = {}
        for other in ("a", "b"):
            if other != identifier:
                latest = workflow.history(self.run / "api/slices" / other)[-1]
                bindings[other] = {"path": str(latest[1]), "sha256": workflow.sha(latest[1])}
        return self.artifact(slice_id=identifier, mode=mode, user_authorization="Approved alignment checkpoint",
            author_agent_id=event[2]["author_agent_id"], previous_state_path=str(event[1]),
            previous_state_sha256=workflow.sha(event[1]), contract_sha256=workflow.sha(self.contract),
            schedule_sha256=workflow.sha(self.schedule), authorization_path=self.integration_auth,
            authorization_sha256=workflow.sha(self.integration_auth), start_manifest=start,
            start_manifest_sha256=workflow.sha(start), at=datetime.now(timezone.utc).isoformat(),
            slice_states=bindings, partial_slices={"c": ["c.txt"]})

    def integration_resume_fixture(self):
        from datetime import datetime, timezone
        self.integration_fixture()
        old = self.integration_request("a")
        old_path = self.save("alignment/a-original.json", old)
        (self.repo / "a.txt").write_text("a2\n")
        self.move_slice("a", "edited-unverified", ["a.txt"], action="integration-fix", integration_path=old_path)
        paused = workflow.history(self.run / "api/slices/a")[-1]
        resume = self.artifact(slice_id="a", author_agent_id="author-a", user_authorization="Fix partial c then resume a",
            paused_state_path=str(paused[1]), paused_state_sha256=workflow.sha(paused[1]),
            superseded_checkpoint_path=old_path, superseded_checkpoint_sha256=workflow.sha(old_path),
            before_manifest=paused[2]["source_manifest"], before_manifest_sha256=workflow.sha(paused[2]["source_manifest"]),
            partial_repair_paths={"c": ["c.txt"]}, approved_at=datetime.now(timezone.utc).isoformat())
        resume_path = self.save("alignment/resume-approval.json", resume)
        (self.repo / "c.txt").write_text("fixed partial c\n")
        start = self.cap(["a.txt", "b.txt", "c.txt"])
        authorization = {**state.load(self.integration_auth), "start_manifest_path": start,
            "start_manifest_sha256": workflow.sha(start), "resume_authorization_path": resume_path,
            "resume_authorization_sha256": workflow.sha(resume_path), "approved_at": datetime.now(timezone.utc).isoformat()}
        auth_path = self.save("alignment/resumed-authorization.json", authorization)
        checkpoint = {**old, "authorization_path": auth_path, "authorization_sha256": workflow.sha(auth_path),
                      "start_manifest": start, "start_manifest_sha256": workflow.sha(start),
                      "at": datetime.now(timezone.utc).isoformat()}
        return checkpoint, resume, authorization, paused

    def reviewed_scope_amendment(self, *, slice_repair=False):
        (self.repo / "doc.txt").write_text("old documentation\n")
        (self.repo / "unused.txt").write_text("belongs to a slice\n")
        self.c["telemetry_policy"] = {"repair_phase_required": True}
        self.c["budget_work_items"] = {"api": "work-1"}
        schedule = state.load(self.schedule)
        schedule["slices"][0]["write_scope"].append("unused.txt")
        self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        for command in (["init", "-q"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
        self.initial_repo = self.cap(["a.txt", "b.txt"], "amend-initial.json")
        self.bases = {"a": self.cap(["a.txt"], "amend-base-a.json"),
                      "b": self.cap(["b.txt"], "amend-base-b.json")}

        def repo_move(status, scope=None, **kwargs):
            events = workflow.history(self.run / "api")
            paths = scope or self.repo_scope
            self.counter += 1
            request = self.save(f"amend-request-{self.counter}.json", {
                "status": status, "source_manifest": self.cap(state.scope_paths(paths)),
                "scope_path": paths, "baseline_dir": str(self.base), **kwargs})
            return workflow.transition(self.contract, "api", request,
                                       str(self.run / "api" / f"state-{len(events) + 1}.json"))

        repo_move("initialized")
        pre = self.save("amend-preflight.json", self.artifact(status="passed", evidence_paths=[
            self.evidence("env.runtime", "static", source=self.cap(["a.txt", "b.txt"]))]))
        repo_move("ready", preflight_path=pre)
        if slice_repair:
            self.accept_amended_slice_after_repair()
        else:
            self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        self.accept("b", "b.txt")
        gate = self.gate("amend-before-gate.json")
        matrix = self.save("amend-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "both slices", "assertion": "pending",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        repo_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                  slice_authors={"a": "author-a", "b": "author-b"}, original_agent_id="original-1")
        repo_move("pre-review-passed", matrix_path=matrix, pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.cap(["a.txt", "b.txt"]))])
        review = self.slice_review("a", ["a.txt", "b.txt"], 1)
        repo_move("reviewed", review_path=review)
        events = workflow.history(self.run / "api")
        anchor = events[-1][2]
        anchor_path = str(events[-1][1])
        state.baseline(self.repo, self.base, "doc.txt")
        authorization = self.artifact(approved_by="user", user_authorization="approve documentation",
            approved_at=datetime.now(timezone.utc).isoformat(), reason="repair confirmed documentation drift",
            contract_sha256=workflow.sha(self.contract), schedule_sha256=workflow.sha(self.schedule),
            previous_state_path=anchor_path, previous_state_sha256=workflow.sha(anchor_path),
            author_agent_id="original-1", before_manifest=anchor["source_manifest"],
            before_manifest_sha256=workflow.sha(anchor["source_manifest"]),
            slice_states=state.load(gate)["slices"], paths=["doc.txt"])
        approved = self.save("amendment.json", authorization)
        return repo_move, matrix, authorization, approved

    def accept_amended_slice_after_repair(self):
        touched = ["a.txt"]
        source = self.repo / touched[0]
        source.write_text("a1\n")
        self.move_slice("a", "implemented", touched, author_agent_id="author-a", matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "incorrect value", "recommendation": "correct the value",
                   "failure_scenario": "a reports the wrong value", "verification_expectation": "inspect a.txt",
                   "criterion_ids": [], "verification_kind": "static"}
        self.move_slice("a", "needs-fix", touched, review_path=self.slice_review("a", touched, 1, [finding]))
        source.write_text("a2\n")
        proof = self.evidence("api-1", "static", source=self.cap(touched), producer="implementer")
        applied = self.save("amend-slice-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "source inspected", "verification_kind": "static",
            "evidence_paths": [proof]}], failed=[], skipped=[]))
        self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        review = self.slice_review("a", touched, 2, dispositions=[
            {"id": "api-1", "status": "resolved", "reason": "source fix inspected", "evidence_paths": [proof]}])
        self.move_slice("a", "reviewed", touched, review_path=review)
        self.move_slice("a", "accepted", touched)

    def apply_scope_amendment(self, approved):
        (self.repo / "doc.txt").write_text("updated documentation\n")
        expanded = self.save("expanded-scope.json", ["a.txt", "b.txt", "doc.txt"])
        final = self.cap(state.scope_paths(expanded))
        amended_gate = str(self.run / "amended-gate.json")
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo, final, amended_gate, approved)
        self.assertEqual(["doc.txt"], state.load(amended_gate)["amended_paths"])
        pair = fixtures.LifecycleFixture.repair_pair(self, "amend-repair")
        return expanded, amended_gate, pair

    def finish_scope_amendment(self, repo_move, matrix, expanded, amended_gate, approved, *, gate_fix=False):
        early = self.evidence("early.tests", source=self.cap(state.scope_paths(expanded)))
        repo_move("pre-review-passed", scope=expanded, matrix_path=matrix,
                  slice_gate_path=amended_gate, pre_review_evidence_paths=[early])
        self.assertEqual("pre-review-passed", workflow.validate_history(self.contract, "api")["latest_status"])
        (self.repo / "source.txt").write_text("unapproved foreign change\n")
        with self.assertRaisesRegex(ValueError, "not owned|unapproved source"):
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                                self.cap(state.scope_paths(expanded)), str(self.run / "foreign-gate.json"), approved)
        (self.repo / "source.txt").write_text("before\n")
        repo_review = self.slice_review("a", state.scope_paths(expanded), 2)
        repo_move("reviewed", scope=expanded, review_path=repo_review)
        if gate_fix:
            scope = state.scope_paths(expanded)
            failure = self.evidence("gate.tests", status="failed", source=self.cap(scope))
            pair = fixtures.LifecycleFixture.repair_pair(self, "gate-repair", action="gate-fix")
            (self.repo / "doc.txt").write_text("corrected after gate failure\n")
            amended_gate = str(self.run / "gate-repair-slice-gate.json")
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo,
                                self.cap(scope), amended_gate, approved)
            repo_move("edited-unverified", scope=expanded, action="gate-fix", slice_gate_path=amended_gate,
                      repair_phase_id=pair, gate_failure_path=failure)
            repo_move("pre-review-passed", scope=expanded, matrix_path=matrix, slice_gate_path=amended_gate,
                      pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(scope))])
            repo_move("reviewed", scope=expanded, review_path=self.slice_review("a", scope, 3))
        repo_move("gates-passed", scope=expanded,
                  gate_evidence_paths=[self.evidence("gate.tests", source=self.cap(state.scope_paths(expanded)))])
        assessment = self.save("amended-assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True, criteria=[{
                "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "fixture scenario checked", "evidence_paths": [
                    self.evidence("fix.ac-1", source=self.cap(state.scope_paths(expanded)))]}]))
        repo_move("verified", scope=expanded, assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        self.assertEqual(1, state.load(self.run / "completion.json")["repos"]["api"]["review_budget"]["used_passes"])

    def amended_predecessor(self, *, gate_fix=False):
        repo_move, matrix, _, approved = self.reviewed_scope_amendment(slice_repair=gate_fix)
        expanded, amended_gate, pair = self.apply_scope_amendment(approved)
        repo_move("edited-unverified", scope=expanded, action="plan-gap", scope_amendment_path=approved,
                  slice_gate_path=amended_gate, repair_phase_id=pair)
        if gate_fix:
            self.finish_scope_amendment(repo_move, matrix, expanded, amended_gate, approved, gate_fix=True)
        return workflow.validate_history(self.contract, "api")

    def new_amendment_successor(self, before, *, read_excludes=None):
        predecessor, run_group = self.contract, self.run.parent
        schedule = state.load(self.schedule)
        _, slice_state, slice_event = workflow.history(self.run / "api/slices/a")[-1]
        fixtures.LifecycleFixture.new_budget_run(self, "successor", predecessor=predecessor, run_group=run_group)
        item = self.c["budget_continuity"][0]
        item["used_passes"] = before["review_fix_count"]
        self.c["budget_continuity"].append({
            **item, "slice_id": "a", "source_slice_id": "a", "used_passes": slice_event["review_fix_count"],
            "source_state_path": str(slice_state), "source_state_sha256": workflow.sha(slice_state)})
        self.c["budget_continuity"][-1].pop("source_history_sha256")
        self.c["successor_scopes"].append({"repo": "api", "slice_id": "a", "work_item": "work-1"})
        self.schedule = self.save("slices-approved.json", {**schedule, "run_id": self.run.name})
        self.c["slice_schedules"]["api"] = {"path": self.schedule, "sha256": workflow.sha(self.schedule)}
        if read_excludes:
            self.c["read_excludes"] = {"api": read_excludes}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "workflow": "fix", "run_id": self.run.name, "repos": ["api"]})
        return predecessor

    def start_repo_recovery(self, used_passes=0, finding_names=("a", "b"), suggestion_first=False, autonomous=False):
        (self.repo / ".gitignore").write_text("vendor/\n")
        (self.repo / "vendor").mkdir()
        self.dependency = self.repo / "vendor/library.js"
        self.dependency.write_text("dependency v1\n")
        (self.repo / "doc.txt").write_text("documentation before\n")
        if "doc" in finding_names:
            self.repo_scope = self.save("repo-scope-with-doc.json", ["a.txt", "b.txt", "doc.txt"])
            state.baseline(self.repo, self.base, "doc.txt")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.c["telemetry_policy"] = {"repair_phase_required": True}
        if autonomous:
            self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Execute the approved plan autonomously",
                "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
                "gate_fix_limit": 3, "technical_retries": 3, "scope_reconciliation_retries": 2, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.dependency_scope = self.save("dependency-scope.json", ["vendor/library.js"])
        self.initial_repo = self.repo_capture()
        self.bases["a"] = self.cap(["a.txt"])
        self.repo_move("initialized", source_manifest=self.initial_repo, source_scope_path=self.dependency_scope)
        self.repo_move("ready", preflight_path=self.save("preflight.json", self.artifact(
            status="passed", evidence_paths=[self.evidence("env.runtime", "static", source=self.repo_capture())])))
        self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        self.accept("b", "b.txt")
        if "gate" in finding_names:
            self.old_gate_path = str((self.run / "original-gate.json").resolve())
            workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo, self.repo_capture(), self.old_gate_path)
        else:
            self.old_gate_path = self.repo_gate("original-gate.json")[0]
        self.repo_matrix = self.save("repo-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "both slices", "assertion": "whole criterion",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.repo_move("implemented", matrix_path=self.repo_matrix, slice_gate_path=self.old_gate_path,
                       slice_authors={"a": "author-a", "b": "author-b"}, original_agent_id="original-1")
        self.findings = [{
            "id": f"api-{index}", "file": "original-gate.json" if name == "gate" else name + ".txt", "line": 1, "severity": "Warning",
            "status": "new", "category": "Logic", "description": "output is incorrect",
            "recommendation": "repair the output", "failure_scenario": "wrong output returned",
            "verification_expectation": "inspect the corrected output", "criterion_ids": ["fix.ac-1"],
            "verification_kind": "static",
        } for index, name in enumerate(finding_names, 1)]
        if suggestion_first:
            self.findings[0]["severity"] = "Suggestion"
            self.findings[0]["criterion_ids"] = []
        self.repo_findings(1)
        for index in range(used_passes):
            phase_id = fixtures.LifecycleFixture.repair_pair(self, f"prior-repair-{index}", action="review-fix")
            result = self.save(f"prior-applied-{index}.json", self.artifact(round=index + 1, applied=[], failed=[],
                skipped=[{"id": item["id"], "reason": "repair attempt left the finding open"} for item in self.findings]))
            self.repo_move("edited-unverified", action="review-fix", repair_phase_id=phase_id, applied_path=result)
            self.repo_findings(index + 2)
        self.repo_before_path, self.repo_before = workflow.history(self.run / "api")[-1][1:]
        self.original_slices = {identifier: self.slice_latest(identifier)[0] for identifier in ("a", "b")}
        self.checkpoints = {}

    def repo_capture(self, scope=None):
        return self.cap(state.scope_paths(scope or self.repo_scope) + ["vendor/library.js"])

    def repo_move(self, status, scope=None, **fields):
        request = {"status": status, "source_manifest": fields.pop("source_manifest", None) or self.repo_capture(scope),
                   **fields}
        if status == "initialized":
            request.update(scope_path=self.repo_scope, baseline_dir=str(self.base))
        if scope:
            request["scope_path"] = scope
        self.counter += 1
        request_path = self.save(f"repo-request-{self.counter}.json", request)
        sequence = len(workflow.history(self.run / "api")) + 1
        return workflow.transition(self.contract, "api", request_path,
                                   str(self.run / "api" / f"state-{sequence}.json"))

    def repo_findings(self, round_number):
        self.repo_move("pre-review-passed", pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.repo_capture())])
        findings = [{**item, "status": "recurring"} for item in self.findings] if round_number > 1 else self.findings
        review_path = self.repo_review(round_number, findings=findings)
        if any(item["file"] == "original-gate.json" for item in findings):
            review = json.loads(Path(review_path).read_text())
            review["finding_path_root"] = str(self.run.resolve())
            Path(review_path).write_text(json.dumps(review))
        self.repo_move("needs-fix", review_path=review_path)

    def repo_review(self, round_number, findings=None, dispositions=None, scope=None):
        return self.slice_review("whole", state.scope_paths(scope or self.repo_scope),
                                 round_number, findings, dispositions, source=self.repo_capture(scope))

    def repo_gate(self, name, scope=None, amendment=None):
        source = self.repo_capture(scope)
        path = str(self.run / name)
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo, source, path, amendment)
        return path, source

    def slice_latest(self, identifier):
        return workflow.history(self.run / "api" / "slices" / identifier)[-1][1:]

    @staticmethod
    def reference(path):
        return {"path": str(path), "sha256": workflow.sha(path)}

    def authorize_repo_slice_repairs(self, edit_paths=None, recertify=()):
        start = self.repo_capture()
        starting = {}
        for identifier in ("a", "b"):
            path, event = self.slice_latest(identifier)
            starting[identifier] = {"state_path": str(path), "state_sha256": workflow.sha(path),
                                    "author_agent_id": event["author_agent_id"]}
        self.repo_integration_auth = self.save(f"authorization-{self.counter}.json", self.artifact(
            user_authorization="User approves repairs to the findings of the repo review",
            approved_at=datetime.now(timezone.utc).isoformat(), contract_sha256=workflow.sha(self.contract),
            schedule_sha256=workflow.sha(self.schedule), starting_slices=starting,
            start_manifest_path=start, start_manifest_sha256=workflow.sha(start),
            edit_paths=edit_paths if edit_paths is not None else {"a": ["a.txt"], "b": ["b.txt"]},
            recertify_slices=list(recertify)))

    def repo_slice_checkpoint(self, identifier, mode):
        start = self.cap(["a.txt", "b.txt"])
        anchor, event = self.slice_latest(identifier)
        sibling = "a" if identifier == "b" else "b"
        return self.save(f"checkpoint-{identifier}-{self.counter}.json", self.artifact(
            slice_id=identifier, mode=mode, user_authorization="Approved repo integration repair",
            author_agent_id=event["author_agent_id"], previous_state_path=str(anchor),
            previous_state_sha256=workflow.sha(anchor), contract_sha256=workflow.sha(self.contract),
            schedule_sha256=workflow.sha(self.schedule), authorization_path=self.repo_integration_auth,
            authorization_sha256=workflow.sha(self.repo_integration_auth), start_manifest=start,
            start_manifest_sha256=workflow.sha(start), at=datetime.now(timezone.utc).isoformat(),
            slice_states={sibling: self.reference(self.slice_latest(sibling)[0])}))

    def repair_repo_slice(self, identifier, *, mode="repair", finish=True, checkpointed=True):
        previous = self.slice_latest(identifier)[1]
        touched = [identifier + ".txt"]
        fields = {}
        if checkpointed:
            self.checkpoints[identifier] = self.repo_slice_checkpoint(identifier, mode)
            fields["integration_path"] = self.checkpoints[identifier]
        if mode == "repair":
            (self.repo / touched[0]).write_text(identifier + "2\n")
            self.move_slice(identifier, "edited-unverified", touched, action="integration-fix", **fields)
            fields = {}
        else:
            fields["action"] = "dependency-recheck"
        self.move_slice(identifier, "pre-review-passed", touched, **fields, pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.cap(touched))])
        if finish:
            self.move_slice(identifier, "reviewed", touched,
                            review_path=self.slice_review(identifier, touched, previous["latest_review_round"] + 1))
            self.move_slice(identifier, "accepted", touched)

    def prepare_repo_recovery(self, edited=("a", "b"), cite_source=False):
        gate, self.repaired_source = self.repo_gate("recovery-gate.json")
        applied = []
        skipped = []
        for item in self.findings:
            if item["file"][0] in edited:
                proof = self.evidence(item["id"], "static", source=self.repaired_source)
                if cite_source:
                    record = state.load(proof)
                    source_file = str(self.repo / item["file"])
                    record["artifact_paths"] = [source_file]
                    record["artifact_hashes"] = workflow.seal_files([self.repaired_source, source_file])
                    proof = self.save(f"source-proof-{item['id']}.json", record)
                applied.append({"id": item["id"], "verification_kind": "static", "verified": "inspected repair",
                                "evidence_paths": [proof]})
            else:
                skipped.append({"id": item["id"], "reason": "no repair attempted"})
        self.applied = self.save("recovery-applied.json", self.artifact(
            round=self.repo_before["latest_review_round"], applied=applied, failed=[], skipped=skipped))
        self.recovery = self.artifact(
            previous_state=self.reference(self.repo_before_path), review=self.reference(self.repo_before["review_path"]),
            slice_gate=self.reference(gate), applied=self.reference(self.applied),
            slices={identifier: {"previous_state": self.reference(self.original_slices[identifier]),
                                 "accepted_state": self.reference(self.slice_latest(identifier)[0]),
                                 "checkpoint": self.reference(checkpoint)}
                    for identifier, checkpoint in self.checkpoints.items()},
            finding_slices={item["id"]: [item["file"][0]] for item in self.findings if item["file"][0] in edited})
        self.recovery_path = self.save("repo-recovery.json", self.recovery)

    def recover_repo(self, **fields):
        return self.repo_move("edited-unverified", **{
            "source_manifest": self.repaired_source, "action": "review-fix",
            "slice_repair_recovery_path": self.recovery_path, **fields})

    def recovery_grant(self, **fields):
        return self.save(f"recovery-grant-{len(fields)}.json", self.artifact(**{
            "workflow": "fix", "purpose": "review-fix", "additional_passes": 1, "approved_by": "user",
            "approved_at": datetime.now(timezone.utc).isoformat(), "reason": "Complete accepted slice repairs",
            "approval_question": "Approve one repo repair pass?", "user_authorization": "Approve one pass",
            "contract_sha256": workflow.sha(self.contract), "previous_state_path": str(self.repo_before_path),
            "previous_state_sha256": workflow.sha(self.repo_before_path), "review_path": self.repo_before["review_path"],
            "review_sha256": workflow.sha(self.repo_before["review_path"]),
            "review_round": self.repo_before["latest_review_round"], "finding_ids": ["api-1", "api-2"],
            "slice_repair_recovery_sha256": workflow.sha(self.recovery_path), **fields}))

    def close_recovered_review(self):
        self.repo_move("pre-review-passed", pre_review_evidence_paths=[
            self.evidence("early.tests", source=self.repo_capture())])
        packet = self.run / "recovery-packet"
        workflow.packet(self.contract, "api", self.repo_scope, str(self.base), str(packet))
        index = state.load(packet / "index.json")
        self.assertEqual((self.applied, self.recovery_path), (index["applied_path"], index["slice_repair_recovery_path"]))
        dispositions = [{"id": item["id"], "status": "resolved", "reason": "rechecked repo repair",
                         "evidence_paths": [self.evidence(item["id"], "static", source=self.repo_capture(),
                                                          producer="reviewer")]}
                        for item in self.findings]
        next_round = self.repo_before["latest_review_round"] + 1
        slice_review = self.slice_latest("b")[1]["review_path"]
        with self.assertRaisesRegex(ValueError, "fresh independent repo review"):
            self.repo_move("reviewed", review_path=slice_review)
        review_copy = self.run / "slice-review-copy.json"
        review_copy.write_bytes(Path(slice_review).read_bytes())
        with self.assertRaisesRegex(ValueError, "fresh independent repo review"):
            self.repo_move("reviewed", review_path=str(review_copy))
        with self.assertRaisesRegex(ValueError, "closed-finding adjudication"):
            self.repo_move("reviewed", review_path=self.repo_review(next_round))
        return self.repo_move("reviewed", review_path=self.repo_review(next_round, dispositions=dispositions))
