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

import test_ship_workflow as fixtures

SCRIPT = fixtures.SCRIPT
workflow = fixtures.workflow
state = fixtures.state


class SliceLifecycleTests(unittest.TestCase):
    """Sequential slice lifecycle: own review budget, ownership, staleness, gate before the repo lifecycle."""

    save, capture, artifact, evidence = (fixtures.LifecycleTests.save, fixtures.LifecycleTests.capture,
                                         fixtures.LifecycleTests.artifact, fixtures.LifecycleTests.evidence)
    slice_item = fixtures.LifecycleTests.slice_item
    build_schedule = fixtures.LifecycleTests.schedule
    def setUp(self):
        fixtures.LifecycleTests.setUp(self, "plans/.fix-runs/run-1")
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

    def test_non_git_slice_enumeration_respects_exclusions(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("fixture")
        self.c["read_excludes"] = {"api": ["private"]}
        self.assertEqual(["a.txt"], workflow.slice_capture_paths(self.c, "api", ["a*"]))
        with self.assertRaisesRegex(ValueError, "write scope intersects read_excludes"):
            workflow.slice_capture_paths(self.c, "api", ["**"])
        src = self.repo / "src"
        src.mkdir()
        (src / "a.py").write_text("fixture")
        (src / "private").mkdir()
        self.c["read_excludes"] = {"api": ["src/private"]}
        self.assertEqual(["src/a.py"], workflow.slice_capture_paths(self.c, "api", ["src/*.py"]))

    def test_slice_transition_does_not_read_excluded_request(self):
        protected = self.repo / "private"
        protected.mkdir()
        request = protected / "request.json"
        request.write_text('{}')
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        load = state.load

        def guarded_load(path, *args, **kwargs):
            self.assertNotEqual(request, Path(path), "Excluded slice request was read")
            return load(path, *args, **kwargs)

        with patch.object(state, "load", side_effect=guarded_load):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.slice_transition(self.contract, "api", "a", self.schedule, str(request),
                                          str(self.run / "api/slices/a/state-1.json"))

    def test_slice_transition_rejects_symlinked_history(self):
        directory = self.run / "api/slices/a"
        directory.parent.mkdir(parents=True, exist_ok=True)
        outside = self.root / "external-slice-history"
        outside.mkdir()
        directory.symlink_to(outside, target_is_directory=True)
        request = self.save("slice-transition-request.json", {"status": "implemented"})
        with self.assertRaises((ValueError, OSError)):
            workflow.slice_transition(self.contract, "api", "a", self.schedule, request,
                                      str(directory / "state-1.json"))
        self.assertEqual([], list(outside.iterdir()))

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

    def test_frozen_slice_schedule_does_not_require_later_repo_criteria(self):
        value = workflow.contract(self.contract)
        added = {**value["criteria"][0], "id": "fix.added"}
        value["criteria"].append(added)
        value["_fix_amendments"] = [{"criteria": [added]}]
        schedule, _ = workflow.checked_slice_schedule(value, "api", self.schedule)
        self.assertEqual(["fix.ac-1"], schedule["cross_slice_criteria"])

    def test_non_git_slice_enumeration_refuses_directory_symlink_swap(self):
        directory = self.repo / "src"
        directory.mkdir()
        (directory / "file.txt").write_text("fixture")
        protected = self.root / "outside"
        protected.mkdir()
        (protected / "secret.txt").write_text("fixture")
        original_stat = os.stat
        swapped = False

        def swap_after_stat(path, *args, **kwargs):
            nonlocal swapped
            result = original_stat(path, *args, **kwargs)
            if path == "src" and kwargs.get("dir_fd") is not None and not swapped:
                swapped = True
                directory.rename(self.repo / "moved")
                directory.symlink_to(protected, target_is_directory=True)
            return result

        with patch.object(os, "stat", side_effect=swap_after_stat):
            with self.assertRaises(OSError):
                workflow.slice_capture_paths(self.c, "api", ["**"])
        self.assertTrue(swapped)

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

    def test_replacement_carries_slice_started_before_repo_state(self):
        self.replacement_with_partial_slice_repairs()

    def test_slice_only_replacement_reaches_completion_with_fresh_review(self):
        self.replacement_with_partial_slice_repairs(finish_slice_only=True)

    def test_slice_only_replacement_rejects_wip_between_generations(self):
        self.replacement_with_partial_slice_repairs(intervening_wip=True)

    def test_slice_only_review_base_rejects_unrecorded_blocked_edit(self):
        self.assert_slice_only_blocked_source_is_rejected("foreign WIP\n")

    def test_slice_only_review_base_rejects_unrecorded_reversion(self):
        self.assert_slice_only_blocked_source_is_rejected("a0\n")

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

    def test_slice_only_review_base_inherits_intermediate_read_excludes(self):
        private = self.repo / "private"
        private.mkdir()
        forbidden = private / "contract.json"
        forbidden.write_text("must not be read")
        self.c["read_excludes"] = {"api": ["private"]}
        self.c["budget_continuity"] = [{"repo": "api", "slice_id": "a", "source_slice_id": "a",
                                        "source_contract_path": str(forbidden)}]
        self.save("contract.json", self.c)
        source_manifest = self.cap(["a.txt"], "slice-only-manifest.json")
        state_dir = self.run / "api/slices/a"
        state_dir.mkdir(parents=True)
        event_path = state_dir / "state-1.json"
        event_path.write_text(json.dumps({"status": "implemented", "at": datetime.now(timezone.utc).isoformat(),
                                          "base_manifest": self.bases["a"], "source_manifest": source_manifest,
                                          "source_fingerprint": state.load(source_manifest)["fingerprint"],
                                          "schedule_sha256": self.c["slice_schedules"]["api"]["sha256"],
                                          "artifact_hashes": workflow.seal_files([self.bases["a"], source_manifest]),
                                          "touched": ["a.txt"]}))
        successor = self.run.parent / "next"
        successor.mkdir()
        item = {"repo": "api", "slice_id": "a", "source_slice_id": "a", "source_contract_path": self.contract,
                "source_state_sha256": workflow.sha(event_path), "source_history_sha256": "history"}
        value = {**self.c, "run_id": successor.name, "budget_continuity": [item],
                 "read_excludes": {}, "original_review_base": {"repo": "api", "initial_manifest": self.bases["a"],
                                                               "first_touch_baseline": str(self.base)}}
        audit = {"state_sha256": item["source_state_sha256"], "state_path": str(event_path),
                 "history_sha256": "history"}
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", return_value=audit), \
                patch.object(workflow, "guarded_load", wraps=workflow.guarded_load) as loads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"], str(self.base))
        self.assertNotIn(forbidden, [Path(call.args[0]) for call in loads.call_args_list])

    def test_slice_only_review_base_inherits_excludes_across_slice_branches(self):
        private = self.repo / "private"
        private.mkdir()
        forbidden = private / "contract.json"
        forbidden.write_text("must not be read")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        source_manifest = self.cap(["a.txt"], "branch-a-source.json")
        directory = self.run / "api/slices/a"
        directory.mkdir(parents=True)
        event_path = directory / "state-1.json"
        event_path.write_text(json.dumps({"status": "implemented", "at": datetime.now(timezone.utc).isoformat(),
            "base_manifest": self.bases["a"], "source_manifest": source_manifest,
            "source_fingerprint": state.load(source_manifest)["fingerprint"],
            "schedule_sha256": self.c["slice_schedules"]["api"]["sha256"],
            "artifact_hashes": workflow.seal_files([self.bases["a"], source_manifest]), "touched": ["a.txt"]}))
        first = {"repo": "api", "slice_id": "a", "source_slice_id": "a", "source_contract_path": self.contract,
                 "source_state_sha256": workflow.sha(event_path), "source_history_sha256": "history"}
        second = {"repo": "api", "slice_id": "b", "source_slice_id": "b", "source_contract_path": str(forbidden)}
        successor = self.run.parent / "branch-successor"
        successor.mkdir()
        value = {**self.c, "run_id": successor.name, "budget_continuity": [first, second], "read_excludes": {},
                 "inherited_read_policy": {"repo_paths": {"api": str(self.repo)},
                                           "read_excludes": {"api": ["private"]}},
                 "original_review_base": {"repo": "api", "initial_manifest": self.bases["a"],
                                          "first_touch_baseline": str(self.base)}}
        audit = {"state_sha256": first["source_state_sha256"], "state_path": str(event_path),
                 "history_sha256": "history"}
        incomplete = copy.deepcopy(value)
        incomplete["inherited_read_policy"] = {"repo_paths": {}, "read_excludes": {}}
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", return_value=audit), \
                patch.object(workflow, "guarded_load", wraps=workflow.guarded_load) as loads:
            with self.assertRaisesRegex(ValueError, "Inherited read policy omits a predecessor exclusion"):
                workflow.slice_only_review_base(incomplete, "api", successor / "contract.json", ["a.txt"],
                                                str(self.base))
        self.assertNotIn(forbidden, [Path(call.args[0]) for call in loads.call_args_list])
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", return_value=audit), \
                patch.object(workflow, "guarded_load", wraps=workflow.guarded_load) as loads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"], str(self.base))
        self.assertNotIn(forbidden, [Path(call.args[0]) for call in loads.call_args_list])
        value["budget_continuity"] = [second, first]
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", return_value=audit), \
                patch.object(workflow, "guarded_load", wraps=workflow.guarded_load) as loads:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"], str(self.base))
        self.assertNotIn(forbidden, [Path(call.args[0]) for call in loads.call_args_list])

    def test_slice_only_review_base_rejects_different_first_touch_bases(self):
        self.c["budget_work_items"] = {"api": "work-1"}
        self.save("contract.json", self.c)
        base_a = self.cap(["a.txt", "b.txt"], "earliest-a.json")
        (self.repo / "a.txt").write_text("a already changed\n")
        base_b = self.cap(["a.txt", "b.txt"], "later-b.json")
        source_a = self.cap(["a.txt", "b.txt"], "slice-a-source.json")
        (self.repo / "b.txt").write_text("b changed\n")
        source_b = self.cap(["a.txt", "b.txt"], "slice-b-source.json")
        items, audits = [], {}
        for identifier, base, source, at in (("a", base_a, source_a, "2026-01-01T00:02:00+00:00"),
                                              ("b", base_b, source_b, "2026-01-01T00:01:00+00:00")):
            directory = self.run / "api/slices" / identifier
            directory.mkdir(parents=True)
            path = directory / "state-1.json"
            path.write_text(json.dumps({"status": "implemented", "at": at, "base_manifest": base,
                                        "source_manifest": source, "source_fingerprint": state.load(source)["fingerprint"],
                                        "schedule_sha256": self.c["slice_schedules"]["api"]["sha256"],
                                        "artifact_hashes": workflow.seal_files([base, source]),
                                        "touched": [identifier + ".txt"]}))
            item = {"repo": "api", "slice_id": identifier, "source_slice_id": identifier,
                    "source_contract_path": self.contract, "source_state_sha256": workflow.sha(path),
                    "source_history_sha256": "history-" + identifier}
            items.append(item)
            audits[identifier] = {"state_sha256": item["source_state_sha256"], "state_path": str(path),
                                   "history_sha256": item["source_history_sha256"]}
        successor = self.run.parent / "parallel-successor"
        successor.mkdir()
        value = {**self.c, "run_id": successor.name, "budget_continuity": items,
                 "inherited_read_policy": {"repo_paths": {}, "read_excludes": {}},
                 "original_review_base": {"repo": "api", "initial_manifest": base_b,
                                          "first_touch_baseline": str(self.base)}}
        def audit(_, __, identifier, **kwargs):
            return audits[identifier]
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", side_effect=audit):
            with self.assertRaisesRegex(ValueError, "Slice-only bases disagree for path: a.txt"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt", "b.txt"],
                                                str(self.base))
            event_path = self.run / "api/slices/a/state-1.json"
            event = state.load(event_path)
            event["artifact_hashes"].pop(source_a)
            event_path.write_text(json.dumps(event))
            items[0]["source_state_sha256"] = workflow.sha(event_path)
            audits["a"]["state_sha256"] = items[0]["source_state_sha256"]
            with self.assertRaisesRegex(ValueError, "source_manifest lacks a valid history seal"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt", "b.txt"],
                                                str(self.base))

    def test_slice_only_review_base_rejects_intermediate_head_change(self):
        parent = self.run.parent
        paths, audits = {}, {}
        previous = None
        for index, (name, base_head, result_head) in enumerate((
                ("one", "original", "temporary"), ("two", "temporary", "original"),
                ("three", "original", "original")), 1):
            root = parent / name
            directory = root / "api/slices/a"
            directory.mkdir(parents=True)
            manifest_paths = []
            for suffix, head in (("base", base_head), ("source", result_head)):
                data = state.capture(self.repo, ["a.txt"])
                data["head"] = head
                data["fingerprint"] = state.digest({key: data[key] for key in ("repo_path", "head", "files")})
                path = root / f"{suffix}.json"
                path.write_text(json.dumps(data))
                manifest_paths.append(path)
            event_path = directory / "state-1.json"
            schedule_path = root / "slices-approved.json"
            schedule = state.load(self.schedule)
            schedule["run_id"] = name
            schedule_path.write_text(json.dumps(schedule))
            event_path.write_text(json.dumps({"status": "implemented", "at": f"2026-01-01T00:0{index}:00+00:00",
                                             "base_manifest": str(manifest_paths[0]),
                                             "source_manifest": str(manifest_paths[1]),
                                             "source_fingerprint": state.load(manifest_paths[1])["fingerprint"],
                                             "schedule_sha256": workflow.sha(schedule_path),
                                             "artifact_hashes": workflow.seal_files(manifest_paths),
                                             "touched": ["a.txt"]}))
            contract = root / "contract.json"
            prior = [] if previous is None else [previous]
            contract.write_text(json.dumps({"schema_version": 2, "run_id": name, "workflow": "fix", "repos": ["api"],
                                            "repo_paths": {"api": str(self.repo)}, "budget_continuity": prior,
                                            "slice_schedules": {"api": {"path": str(schedule_path),
                                                                        "sha256": workflow.sha(schedule_path)}}}))
            previous = {"repo": "api", "slice_id": "a", "source_slice_id": "a",
                        "source_contract_path": str(contract), "source_state_sha256": workflow.sha(event_path),
                        "source_history_sha256": "history-" + name}
            audits[str(contract)] = {"state_sha256": previous["source_state_sha256"], "state_path": str(event_path),
                                     "history_sha256": previous["source_history_sha256"]}
            paths[name] = manifest_paths[0]
        successor = parent / "next"
        successor.mkdir()
        value = {**self.c, "run_id": successor.name, "budget_continuity": [previous],
                 "original_review_base": {"repo": "api", "initial_manifest": str(paths["one"]),
                                          "first_touch_baseline": str(self.base)}}
        def audit(path, _repo, _slice, **kwargs):
            return audits[str(path)]
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", side_effect=audit):
            with self.assertRaisesRegex(ValueError, "HEAD changed during work"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"], str(self.base))

    def test_slice_only_review_base_rejects_head_change_inside_history(self):
        base = state.capture(self.repo, ["a.txt"])
        base["head"] = "original"
        base["fingerprint"] = state.digest({key: base[key] for key in ("repo_path", "head", "files")})
        base_path = self.save("head-original.json", base)
        changed = dict(base, head="temporary")
        changed["fingerprint"] = state.digest({key: changed[key] for key in ("repo_path", "head", "files")})
        changed_path = self.save("head-temporary.json", changed)
        directory = self.run / "api/slices/a"
        directory.mkdir(parents=True)
        for index, (status, source) in enumerate((("implemented", base_path), ("pre-review-passed", changed_path),
                                                   ("reviewed", base_path)), 1):
            (directory / f"state-{index}.json").write_text(json.dumps({
                "status": status, "at": f"2026-01-01T00:0{index}:00+00:00", "base_manifest": base_path,
                "source_manifest": source, "source_fingerprint": state.load(source)["fingerprint"],
                "schedule_sha256": self.c["slice_schedules"]["api"]["sha256"],
                "artifact_hashes": workflow.seal_files([base_path, source]),
                "touched": ["a.txt"]}))
        latest = directory / "state-3.json"
        item = {"repo": "api", "slice_id": "a", "source_slice_id": "a", "source_contract_path": self.contract,
                "source_state_sha256": workflow.sha(latest), "source_history_sha256": "history"}
        audit = {"state_sha256": item["source_state_sha256"], "state_path": str(latest), "history_sha256": "history"}
        successor = self.run.parent / "head-successor"
        successor.mkdir()
        value = {**self.c, "run_id": successor.name, "budget_continuity": [item],
                 "original_review_base": {"repo": "api", "initial_manifest": base_path,
                                          "first_touch_baseline": str(self.base)}}
        with patch.object(workflow, "budget_continuity"), patch.object(workflow, "audit_slice_history", return_value=audit):
            with self.assertRaisesRegex(ValueError, "HEAD changed during work"):
                workflow.slice_only_review_base(value, "api", successor / "contract.json", ["a.txt"], str(self.base))

    def test_replacement_refuses_uncaptured_glob_source(self):
        self.replacement_with_partial_slice_repairs(extra_unrecorded=True)

    def test_replacement_refuses_unconfirmed_partial_repair(self):
        self.replacement_with_partial_slice_repairs(missing_evidence=True)

    def test_replacement_refuses_completed_partial_repair_without_accounting(self):
        self.replacement_with_partial_slice_repairs(completed_repair=True)

    def test_replacement_recovers_partial_repair_from_fresh_author(self):
        self.replacement_with_partial_slice_repairs(partial_rotation=True)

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

    def test_late_deliverable_requires_final_review_gates_and_completion(self):
        directory = self.root.resolve() / "store"
        fixtures.LifecycleTests.declare_store(self, directory)
        output = directory / "summary.txt"
        self.c["deliverables"] = {"api": [{"id": "summary", "path": str(output), "store": "data",
                                              "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        check = self.c["required_gates"]["api"][0]
        check.pop("command")
        check.update(argv=[sys.executable, "-I", "-B", "-c",
                           f"assert open({str(output)!r}).read() == 'second version'"],
                     input_paths=[str(output)], external_input_stores={str(output): "data"})
        self.save("contract.json", self.c)
        self.whole_repo_move("initialized")
        preflight = self.evidence("env.runtime", "static", source=self.cap(["a.txt", "b.txt"]))
        self.whole_repo_move("ready", preflight_path=self.save("preflight.json", self.artifact(
            status="passed", evidence_paths=[preflight])))
        cli = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "snapshot-deliverables", "--contract", self.contract,
                              "--repo", "api", "--out-dir", str(self.run / "early"), "--slice", "a", "--schedule", self.schedule],
                             capture_output=True, text=True, check=True)
        early = state.load(cli.stdout.splitlines()[0])
        self.assertEqual((["summary"], []), (early["pending"], early["deliverables"]))
        self.accept("a", "a.txt")
        self.accept("b", "b.txt")
        self.assertEqual("pending", workflow.digest(self.contract, "api")["slices"]["a"]["deliverables"][0]["status"])
        gate = self.gate()
        matrix = self.save("matrix-whole.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "both parts", "assertion": "whole output",
            "status": "unverified", "reason": "whole criterion pending", "evidence_paths": []}]))
        self.whole_repo_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                             slice_authors={"a": "author-a", "b": "author-b"})
        self.source_state = self.cap(["a.txt", "b.txt"])
        proof = self.evidence("early.tests", source=self.source_state)
        with self.assertRaisesRegex(ValueError, "Missing required deliverable manifest"):
            self.whole_repo_move("pre-review-passed", pre_review_evidence_paths=[proof])
        with self.assertRaisesRegex(ValueError, "Cannot open STORE file"):
            workflow.snapshot_deliverables(self.contract, "api", str(self.run / "whole-missing"))
        output.write_text("first version")
        one = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "whole-one"))
        with self.assertRaisesRegex(ValueError, "Proof does not bind"):
            self.whole_repo_move("pre-review-passed", deliverable_manifest_path=one, pre_review_evidence_paths=[proof])
        self.whole_repo_move("pre-review-passed", deliverable_manifest_path=one,
                             pre_review_evidence_paths=[self.reviewed_artifact(proof, one)])
        output.write_text("second version")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.whole_repo_move("reviewed", review_path=self.slice_review("a", ["a.txt", "b.txt"], 1))
        self.assertEqual("stale", workflow.digest(self.contract, "api")["deliverables"][0]["status"])
        repaired = self.whole_repo_move("edited-unverified", action="binding-recheck")
        self.assertEqual(0, repaired["review_fix_count"])
        two = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "whole-two"))
        proof = self.reviewed_artifact(self.evidence("early.tests", source=self.source_state), two)
        self.whole_repo_move("pre-review-passed", deliverable_manifest_path=two, pre_review_evidence_paths=[proof])
        candidate = self.slice_review("a", ["a.txt", "b.txt"], 1)
        with self.assertRaisesRegex(ValueError, "Proof does not bind"):
            self.whole_repo_move("reviewed", review_path=candidate)
        self.whole_repo_move("reviewed", review_path=self.reviewed_artifact(candidate, two))
        out = self.run / "gates"
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")), "gates",
                                 "--contract", self.contract, "--repo", "api", "--scope", self.repo_scope,
                                 "--out-dir", str(out), "--phase-id", "gates-1"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        gate_proof = str(out / "gate.tests-record.json")
        self.whole_repo_move("gates-passed", gate_evidence_paths=[gate_proof])
        accepted = self.reviewed_artifact(self.evidence("fix.ac-1", source=self.source_state), two)
        assessment = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario checked", "evidence_paths": [accepted]}]))
        self.whole_repo_move("verified", assessment_path=self.reviewed_artifact(assessment, two))
        certificate = self.run / "completion.json"
        confirm = workflow.confirm_completion_versions

        def replace_before_certificate(value, summaries):
            output.write_text("late concurrent change")
            confirm(value, summaries)

        with patch.object(workflow, "confirm_completion_versions", side_effect=replace_before_certificate):
            with self.assertRaisesRegex(ValueError, "STORE path changed during completion"):
                workflow.complete(self.contract, str(certificate))
        self.assertFalse(certificate.exists())

        # Restoring the original bytes still requires a new certification cycle.
        output.write_text("second version")
        self.whole_repo_move("edited-unverified", action="binding-recheck")
        two = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "whole-final"))
        proof = self.reviewed_artifact(self.evidence("early.tests", source=self.source_state), two)
        self.whole_repo_move("pre-review-passed", deliverable_manifest_path=two, pre_review_evidence_paths=[proof])
        review = self.reviewed_artifact(self.slice_review("a", ["a.txt", "b.txt"], 2), two)
        self.whole_repo_move("reviewed", review_path=review)
        final_gates = self.run / "gates-final"
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")), "gates",
                                 "--contract", self.contract, "--repo", "api", "--scope", self.repo_scope,
                                 "--out-dir", str(final_gates), "--phase-id", "gates-2"], capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.whole_repo_move("gates-passed", gate_evidence_paths=[str(final_gates / "gate.tests-record.json")])
        final_assessment = state.load(assessment)
        final_assessment["criteria"][0]["evidence_paths"] = [self.reviewed_artifact(
            self.evidence("fix.ac-1", source=self.source_state), two)]
        assessment = self.save("assessment-final.json", final_assessment)
        self.whole_repo_move("verified", assessment_path=self.reviewed_artifact(assessment, two))
        workflow.complete(self.contract, str(certificate))
        record = state.load(certificate)
        self.assertEqual(workflow.sha(output), record["repos"]["api"]["deliverables"][0]["version"]["sha256"])
        self.assertEqual(workflow.sha(output), record["repos"]["api"]["check_inputs"][0]["inputs"][0]["sha256"])
        self.assertNotIn(str(output), record["artifact_hashes"])
        output.unlink()
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaisesRegex(ValueError, "Cannot open STORE file"):
            workflow.complete(self.contract, str(certificate))

    def test_slice_deliverable_stales_accepted_slice_until_rechecked(self):
        output = self.root / "slice.txt"
        self.c["deliverables"] = {"api": [{"id": "slice", "path": str(output), "criterion_ids": ["fix.ac-1"],
                                              "required_at": {"scope": "slice", "slice_id": "b"}}]}
        self.save("contract.json", self.c)
        for command in (["init", "-q"], ["add", "-A"],
                        ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
        self.initial_repo = self.cap(["a.txt", "b.txt"])
        self.bases = {identifier: self.cap([identifier + ".txt"]) for identifier in ("a", "b")}
        self.accept("a", "a.txt")
        self.bases["b"] = self.cap(["b.txt"])
        (self.repo / "b.txt").write_text("b1\n")
        self.move_slice("b", "implemented", ["b.txt"], author_agent_id="author-b", matrix_path=self.slice_matrix("b"))
        value = workflow.contract(self.contract)
        item = workflow.selected_slice(value, "api", "b", self.schedule)
        proof = self.evidence("early.tests", source=self.cap(["b.txt"]))
        with self.assertRaisesRegex(ValueError, "Missing required deliverable manifest"):
            self.move_slice("b", "pre-review-passed", ["b.txt"], pre_review_evidence_paths=[proof])
        output.write_text("first")
        snapshot = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "slice-b"), slice_item=item)
        self.move_slice("b", "pre-review-passed", ["b.txt"], deliverable_manifest_path=snapshot,
                        pre_review_evidence_paths=[self.reviewed_artifact(proof, snapshot)])
        output.write_text("second")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.move_slice("b", "reviewed", ["b.txt"], review_path=self.slice_review("b", ["b.txt"], 1))
        self.move_slice("b", "edited-unverified", ["b.txt"], action="binding-recheck")
        snapshot = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "slice-b-2"), slice_item=item)
        proof = self.reviewed_artifact(self.evidence("early.tests", source=self.cap(["b.txt"])), snapshot)
        self.move_slice("b", "pre-review-passed", ["b.txt"], deliverable_manifest_path=snapshot,
                        pre_review_evidence_paths=[proof])
        review = self.reviewed_artifact(self.slice_review("b", ["b.txt"], 1), snapshot)
        self.move_slice("b", "reviewed", ["b.txt"], review_path=review)
        self.move_slice("b", "accepted", ["b.txt"])
        self.gate("current-gate.json")
        output.write_text("third")
        self.assertEqual({"a"}, workflow.accepted_slices(self.contract, "api", {"a", "b"}))
        with self.assertRaisesRegex(ValueError, "differs"):
            self.gate("stale-gate.json")
        start = self.cap(["a.txt", "b.txt"])
        starting = {}
        for identifier in ("a", "b"):
            _, path, event = workflow.history(self.run / "api" / "slices" / identifier)[-1]
            starting[identifier] = {"state_path": str(path), "state_sha256": workflow.sha(path),
                                    "author_agent_id": event["author_agent_id"]}
        self.integration_auth = self.save("alignment/authorization.json", self.artifact(
            user_authorization="Approve republished slice deliverable",
            approved_at=datetime.now(timezone.utc).isoformat(), contract_sha256=workflow.sha(self.contract),
            schedule_sha256=workflow.sha(self.schedule), starting_slices=starting,
            start_manifest_path=start, start_manifest_sha256=workflow.sha(start),
            partial_slices={}, edit_paths={}, recertify_slices=["b"]))
        checkpoint = self.integration_request("b", "dependency-recheck")
        checkpoint["partial_slices"] = {}
        checkpoint.update(start_manifest=start, start_manifest_sha256=workflow.sha(start))
        checkpoint_path = self.save("alignment/b.json", checkpoint)
        snapshot = workflow.snapshot_deliverables(self.contract, "api", str(self.run / "slice-b-3"), slice_item=item)
        proof = self.reviewed_artifact(self.evidence("early.tests", source=self.cap(["b.txt"])), snapshot)
        self.move_slice("b", "pre-review-passed", ["b.txt"], action="dependency-recheck",
                        integration_path=checkpoint_path, deliverable_manifest_path=snapshot,
                        pre_review_evidence_paths=[proof])
        review = self.reviewed_artifact(self.slice_review("b", ["b.txt"], 2), snapshot)
        self.move_slice("b", "reviewed", ["b.txt"], review_path=review)
        accepted = self.move_slice("b", "accepted", ["b.txt"])
        self.assertEqual(0, accepted["review_fix_count"])
        self.gate("fresh-gate.json")

    def test_contract_rejects_unknown_slice_and_shared_check_using_pending_file(self):
        output = str(self.root / "slice.txt")
        entry = {"id": "slice", "path": output, "criterion_ids": ["fix.ac-1"],
                 "required_at": {"scope": "slice", "slice_id": "missing"}}
        self.c["deliverables"] = {"api": [entry]}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "slice must exist"):
            workflow.contract(self.contract)
        entry["required_at"] = {"scope": "repo"}
        self.c["pre_review_checks"]["api"][0]["input_paths"] = [output]
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "pending deliverable"):
            workflow.slice_schedule(self.contract, "api", self.schedule)

    def test_slices_accept_in_order_and_gate_covers_every_change(self):
        with self.assertRaisesRegex(ValueError, "predecessors are not accepted"):
            (self.repo / "b.txt").write_text("b1\n")
            self.move_slice("b", "implemented", ["b.txt"], author_agent_id="author-b",
                            matrix_path=self.slice_matrix("b"))
        (self.repo / "b.txt").write_text("b0\n")
        self.accept("a", "a.txt")
        accepted_b = self.accept("b", "b.txt")
        self.assertEqual({"a"}, set(accepted_b["dependency_states"]))
        with self.assertRaisesRegex(ValueError, "Illegal slice transition"):
            self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 2))
        record = state.load(self.gate())
        self.assertEqual({"a": "author-a", "b": "author-b"}, record["slice_authors"])
        self.assertEqual(["fix.ac-1"], record["cross_slice_criteria"])

    def test_slice_may_not_touch_a_file_owned_by_another_slice(self):
        (self.repo / "b.txt").write_text("b1\n")
        with self.assertRaisesRegex(ValueError, "outside slice write_scope"):
            self.move_slice("a", "implemented", ["a.txt", "b.txt"], author_agent_id="author-a",
                            matrix_path=self.slice_matrix("a"))
        # A non-git capture only sees declared paths, so an undeclared change needs a real git checkout.
        (self.repo / "b.txt").write_text("b0\n")
        for command in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *command], check=True, capture_output=True)
        self.bases["a"] = self.cap(["a.txt"])
        (self.repo / "b.txt").write_text("b1\n")
        with self.assertRaisesRegex(ValueError, "outside the slice's declared touched files"):
            self.move_slice("a", "implemented", ["a.txt"], author_agent_id="author-a",
                            matrix_path=self.slice_matrix("a"))

    def test_gate_rejects_unaccepted_unowned_and_stale_slices(self):
        self.accept("a", "a.txt")
        with self.assertRaisesRegex(ValueError, "Slice not accepted: b"):
            self.gate("g1.json")
        self.accept("b", "b.txt")
        (self.repo / "a.txt").write_text("sneaky\n")
        with self.assertRaisesRegex(ValueError, "Slice a is stale"):
            self.gate("g2.json")
        (self.repo / "a.txt").write_text("a1\n")
        self.gate("g3.json")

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

    def test_slice_deferral_accepts_current_review(self):
        from datetime import datetime, timezone
        self.accept("a", "a.txt")
        touched = ["a.txt"]
        self.move_slice("a", "edited-unverified", touched, action="integration-fix", author_agent_id="author-a")
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Suggestion", "status": "new",
                   "category": "Logic", "description": "extra log", "recommendation": "add log",
                   "failure_scenario": "diagnosis slower", "verification_expectation": "inspect log",
                   "criterion_ids": [], "verification_kind": "static"}
        review_path = self.slice_review("a", touched, 2, [finding])
        self.move_slice("a", "needs-fix", touched, review_path=review_path)
        previous_path, previous = workflow.history(self.run / "api/slices/a")[-1][1:]
        decision = self.save("slice-deferral.json", self.artifact(
            workflow=self.c["workflow"], slice_id="a", contract_sha256=workflow.sha(self.contract), approved_by="user",
            approval_question="Defer?", user_authorization="Defer api-1", reason="Later task",
            approved_at=datetime.now(timezone.utc).isoformat(), previous_state_path=str(previous_path),
            previous_state_sha256=workflow.sha(previous_path), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=2, finding_id="api-1",
            source_fingerprint=previous["source_fingerprint"]))
        result = self.move_slice("a", "reviewed-with-findings", touched, review_deferral_path=decision)
        self.assertEqual(["api-1"], result["deferred_finding_ids"])
        self.move_slice("a", "accepted", touched)
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "a", strict=True)["status"])

    def test_repair_goes_to_the_slice_author_and_review_budget_is_per_slice(self):
        self.accept("a", "a.txt")
        touched = ["a.txt"]
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                   "category": "Logic", "description": "wrong", "recommendation": "fix",
                   "failure_scenario": "x", "verification_expectation": "assert", "criterion_ids": [],
                   "verification_kind": "static"}
        self.move_slice("a", "edited-unverified", touched, action="integration-fix", author_agent_id="author-a")
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        round_number = 2
        for cycle in range(3):
            finding["status"] = "new" if cycle == 0 else "recurring"
            self.move_slice("a", "needs-fix", touched,
                            review_path=self.slice_review("a", touched, round_number, [finding]))
            applied = self.save(f"applied-{cycle}.json", self.artifact(round=round_number, applied=[],
                failed=[{"id": "api-1", "reason": "Edited but unverified: pending"}], skipped=[]))
            with self.assertRaisesRegex(ValueError, "slice author"):
                self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied,
                                author_agent_id="someone-else")
            event = self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)
            self.assertEqual(cycle + 1, event["review_fix_count"])
            self.move_slice("a", "pre-review-passed", touched,
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
            round_number += 1
        finding["status"] = "recurring"
        self.move_slice("a", "needs-fix", touched, review_path=self.slice_review("a", touched, round_number, [finding]))
        applied = self.save("applied-last.json", self.artifact(round=round_number, applied=[],
            failed=[{"id": "api-1", "reason": "Edited but unverified: pending"}], skipped=[]))
        with self.assertRaisesRegex(ValueError, "Slice review-fix budget exhausted"):
            self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=applied)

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

    def test_slice_capsule_handoff_moves_repair_to_fresh_author_and_rejects_misuse(self):
        self.c["author_rotation"] = "capsule"
        self.save("contract.json", self.c)
        self.accept("a", "a.txt")
        touched = ["a.txt"]
        manifest = self.save("slice-capsule-manifest.json", state.capture(self.repo, touched))
        fingerprint = state.capture(self.repo, touched)["fingerprint"]

        def capsule(name, writer, digest=fingerprint):
            return self.save(name, {"schema_version": 2, "run_id": "run-1", "repo": "api", "slice_id": "a",
                                    "written_by": writer, "source_fingerprint": digest,
                                    "manifest_path": manifest})

        with self.assertRaisesRegex(ValueError, "written by the current author"):
            self.move_slice("a", "edited-unverified", touched, action="integration-fix",
                            capsule_handoff={"capsule_path": capsule("c-wrong.json", "someone"),
                                             "new_agent_id": "fresh-a"})
        with self.assertRaisesRegex(ValueError, "must change the author"):
            self.move_slice("a", "edited-unverified", touched, action="integration-fix",
                            capsule_handoff={"capsule_path": capsule("c-same.json", "author-a"),
                                             "new_agent_id": "author-a"})
        event = self.move_slice("a", "edited-unverified", touched, action="integration-fix",
                                capsule_handoff={"capsule_path": capsule("c-ok.json", "author-a"),
                                                 "new_agent_id": "fresh-a"})
        self.assertEqual("fresh-a", event["author_agent_id"])
        self.c.pop("author_rotation")
        self.save("contract.json", self.c)

    def test_author_rotation_value_is_validated(self):
        self.c["author_rotation"] = "sometimes"
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "author_rotation"):
            workflow.contract(self.contract)
        self.c.pop("author_rotation")
        self.save("contract.json", self.c)
        workflow.contract(self.contract)

    def test_human_continuation_preserves_counters_and_grants_one_pass(self):
        from datetime import datetime, timezone
        self.test_repair_goes_to_the_slice_author_and_review_budget_is_per_slice()
        self.move_slice("a", "capped", ["a.txt"], reason="budget exhausted")
        events = workflow.history(self.run / "api/slices/a")
        path, capped = events[-1][1:]
        auth = self.artifact(slice_id="a", author_agent_id="author-a", user_authorization="User grants one pass",
            previous_state_path=str(path), previous_state_sha256=workflow.sha(path),
            approved_at=datetime.now(timezone.utc).isoformat(), additional_passes=1, finding_ids=["api-1"])
        authorization = self.save("continuations/a-1.json", auth)
        for changes in ({"additional_passes": 0}, {"additional_passes": True}, {"slice_id": "b"},
                        {"author_agent_id": "other"}, {"previous_state_sha256": "bad"},
                        {"finding_ids": []}, {"run_id": "foreign"}):
            bad = self.save("bad-continuation.json", {**auth, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.move_slice("a", "needs-fix", ["a.txt"], continuation_path=bad)
        with self.assertRaises(ValueError):
            self.move_slice("a", "needs-fix", ["a.txt"])
        (self.repo / "a.txt").write_text("unauthorized drift")
        with self.assertRaisesRegex(ValueError, "source must be unchanged"):
            self.move_slice("a", "needs-fix", ["a.txt"], continuation_path=authorization)
        (self.repo / "a.txt").write_text("a1\n")
        resumed = self.move_slice("a", "needs-fix", ["a.txt"], continuation_path=authorization)
        self.assertEqual(3, resumed["review_fix_count"])
        self.assertEqual(capped["latest_review_round"], resumed["latest_review_round"])
        self.assertEqual(4, resumed["review_fix_limit"])
        self.assertIn(authorization, resumed["artifact_hashes"])
        applied = self.save("extra-applied.json", self.artifact(round=resumed["latest_review_round"], applied=[],
            failed=[{"id": "api-1", "reason": "Edited but unverified: fixture"}], skipped=[]))
        repaired = self.move_slice("a", "edited-unverified", ["a.txt"], action="review-fix", applied_path=applied)
        self.assertEqual(4, repaired["review_fix_count"])
        self.assertFalse(repaired["is_continuation"])
        self.assertEqual(capped, state.load(path))

    def test_accept_slice_findings_after_budget_exhaustion(self):
        from datetime import datetime, timezone
        self.test_repair_goes_to_the_slice_author_and_review_budget_is_per_slice()
        self.move_slice("a", "capped", ["a.txt"], reason="budget exhausted")
        events = workflow.history(self.run / "api/slices/a")
        path, capped = events[-1][1:]
        review_path = capped["review_path"]
        auth = self.artifact(workflow="fix", slice_id="a", approved_by="user",
            approval_question="Accept findings?", user_authorization="Accept",
            approved_at=datetime.now(timezone.utc).isoformat(), contract_sha256=workflow.sha(self.contract),
            previous_state_path=str(path), previous_state_sha256=workflow.sha(path),
            review_path=review_path, review_sha256=workflow.sha(review_path),
            review_round=capped["latest_review_round"], finding_ids=["api-1"],
            source_fingerprint=capped["source_fingerprint"])
        budget = workflow.review_budget_status(self.contract, "api", "a")
        self.assertEqual(["api-1"], budget["open_finding_ids"])
        self.assertEqual(1, budget["findings_by_severity"]["Warning"])
        approval = self.save("slice-acceptance.json", auth)
        result = self.move_slice("a", "reviewed-with-findings", ["a.txt"], review_acceptance_path=approval)
        self.assertEqual(approval, result["review_acceptance_path"])
        result = self.move_slice("a", "accepted", ["a.txt"])
        self.assertEqual("accepted", result["status"])

    def test_slice_extra_pass_acceptance_survives_repository_completion(self):
        from datetime import datetime, timezone

        def repo_move(status, **kwargs):
            events = workflow.history(self.run / "api")
            self.counter += 1
            request = self.save(f"whole-repo-request-{self.counter}.json", {
                "status": status, "source_manifest": self.cap(["a.txt", "b.txt"]),
                "scope_path": self.repo_scope, "baseline_dir": str(self.base), **kwargs})
            return workflow.transition(self.contract, "api", request,
                                       str(self.run / "api" / f"state-{len(events) + 1}.json"))

        repo_move("initialized")
        proof = self.evidence("env.runtime", "static", source=self.cap(["a.txt", "b.txt"]))
        preflight = self.save("whole-repo-preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        repo_move("ready", preflight_path=preflight)

        self.test_human_continuation_preserves_counters_and_grants_one_pass()
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        finding = {"id": "api-1", "file": "a.txt", "line": 1, "severity": "Warning", "status": "recurring",
                   "category": "Logic", "description": "wrong", "recommendation": "fix",
                   "failure_scenario": "x", "verification_expectation": "assert", "criterion_ids": [],
                   "verification_kind": "static"}
        latest = workflow.history(self.run / "api/slices/a")[-1][2]
        review = self.slice_review("a", ["a.txt"], latest["latest_review_round"] + 1, [finding])
        self.move_slice("a", "needs-fix", ["a.txt"], review_path=review)
        budget = workflow.review_budget_status(self.contract, "api", "a")
        self.assertEqual((4, 4, True), (budget["used_passes"], budget["limit"], budget["exhausted"]))
        self.move_slice("a", "capped", ["a.txt"], reason="additional pass exhausted")
        previous = workflow.history(self.run / "api/slices/a")[-1]
        decision = self.save("slice-extra-acceptance.json", self.artifact(
            workflow="fix", slice_id="a", approved_by="user", approval_question="Accept remaining finding?",
            user_authorization="Accept", approved_at=datetime.now(timezone.utc).isoformat(),
            contract_sha256=workflow.sha(self.contract), previous_state_path=str(previous[1]),
            previous_state_sha256=workflow.sha(previous[1]), review_path=review,
            review_sha256=workflow.sha(review), review_round=previous[2]["latest_review_round"],
            finding_ids=["api-1"], source_fingerprint=previous[2]["source_fingerprint"]))
        decision_record = state.load(decision)
        for index, changes in enumerate(({"slice_id": "b"}, {"finding_ids": []},
                                         {"approved_by": "reviewer"}, {"review_sha256": "wrong"})):
            bad = self.save(f"slice-extra-invalid-{index}.json", {**decision_record, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.move_slice("a", "reviewed-with-findings", ["a.txt"], review_acceptance_path=bad)
        accepted = self.move_slice("a", "reviewed-with-findings", ["a.txt"], review_acceptance_path=decision)
        self.assertEqual((4, 4), (accepted["review_fix_count"], accepted["review_fix_limit"]))
        self.move_slice("a", "accepted", ["a.txt"])
        self.accept("b", "b.txt")
        gate = self.gate("whole-repo-slice-gate.json")
        matrix = self.save("whole-repo-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "slices a+b", "assertion": "whole criterion",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        repo_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                  slice_authors={"a": "author-a", "b": "author-b"})
        repo_move("pre-review-passed", matrix_path=matrix, slice_gate_path=gate,
                  pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt", "b.txt"]))])
        repo_move("reviewed", review_path=self.slice_review("a", ["a.txt", "b.txt"], 1))
        repo_move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests", source=self.cap(["a.txt", "b.txt"]))])
        assessment = self.save("whole-repo-assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "original scenario checked", "evidence_paths": [
                           self.evidence("fix.ac-1", source=self.cap(["a.txt", "b.txt"]))]}]))
        repo_move("verified", assessment_path=assessment)
        workflow.complete(self.contract, str(self.run / "completion.json"))
        certificate = state.load(self.run / "completion.json")
        findings = certificate["repos"]["api"]["open_findings"]
        self.assertEqual([("slice/a", "api-1", decision)], [
            (item["scope"], item["id"], item["review_acceptance_path"]) for item in findings])
        self.assertIn(decision, certificate["artifact_hashes"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        decision_bytes = Path(decision).read_bytes()
        Path(decision).write_bytes(decision_bytes + b" ")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.complete(self.contract, str(self.run / "completion.json"))
        Path(decision).write_bytes(decision_bytes)

    def test_slice_review_fix_allows_source_artifact_to_advance(self):
        touched = ["a.txt"]
        self.build_schedule(
            [self.slice_item("a", touched, contributions=[{"criterion_id": "fix.ac-1", "part": "part a"}])],
            cross=[]
        )

        def finding(identifier):
            return {"id": identifier, "file": "a.txt", "line": 1, "severity": "Warning", "status": "new",
                    "category": "Logic", "description": "source output incorrect", "recommendation": "repair source",
                    "failure_scenario": "source returns wrong value", "verification_expectation": "inspect corrected source",
                    "criterion_ids": ["fix.ac-1"], "verification_kind": "static"}

        def source_proof(identifier, name):
            manifest = self.cap(touched)
            path = self.repo / "a.txt"
            record = self.artifact(
                criterion_id="fix.ac-1", producer="implementer", kind="static", status="passed",
                assertion="corrected source inspected", environment="temporary repo fixture",
                data_scope="a.txt only", before_manifest=manifest, after_manifest=manifest,
                artifact_paths=[str(path)], claims=[{"id": identifier, "assertion": "source assertion checked"}],
                artifact_hashes=workflow.seal_files([manifest, str(path)])
            )
            return self.save(name + ".json", record)

        source = self.repo / "a.txt"
        source.write_text("slice implementation\n")
        self.move_slice("a", "implemented", touched, author_agent_id="author-a",
                        matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
        self.move_slice("a", "needs-fix", touched,
                        review_path=self.slice_review("a", touched, 1, [finding("api-1")]))

        source.write_text("slice fix one\n")
        first_proof = source_proof("api-1", "slice-source-proof-1")
        first_applied = self.save("slice-applied-1.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "source inspected", "verification_kind": "static",
            "evidence_paths": [first_proof]}], failed=[], skipped=[]))
        self.move_slice("a", "edited-unverified", touched, action="review-fix", applied_path=first_applied)
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))],
                        matrix_path=self.slice_matrix("a"))

        round_two_review = self.slice_review(
            "a", touched, 2, [finding("api-2")],
            [{"id": "api-1", "status": "resolved", "reason": "round-one source fix inspected",
              "evidence_paths": [first_proof]}]
        )
        self.move_slice("a", "needs-fix", touched, review_path=round_two_review)
        source.write_text("slice fix two\n")
        second_proof = source_proof("api-2", "slice-source-proof-2")
        second_applied = self.save("slice-applied-2.json", self.artifact(round=2, applied=[{
            "id": "api-2", "verified": "source inspected", "verification_kind": "static",
            "evidence_paths": [second_proof]}], failed=[], skipped=[]))
        repaired = self.move_slice("a", "edited-unverified", touched,
                                   action="review-fix", applied_path=second_applied)
        self.assertEqual("edited-unverified", repaired["status"])
        self.move_slice("a", "pre-review-passed", touched,
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))],
                        matrix_path=self.slice_matrix("a"))
        final_review = self.slice_review(
            "a", touched, 3, [],
            [{"id": "api-2", "status": "resolved", "reason": "round-two source fix inspected",
              "evidence_paths": [second_proof]}]
        )
        self.move_slice("a", "reviewed", touched, review_path=final_review)
        accepted = self.move_slice("a", "accepted", touched)
        self.assertEqual("accepted", accepted["status"])

    def test_repo_lifecycle_requires_a_current_slice_gate(self):
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        private = self.repo / "private"
        private.mkdir()
        secret = private / "secret"
        secret.write_text("secret")
        def repo_move(status, **kwargs):
            events = workflow.history(self.run / "api")
            self.counter += 1
            request = self.save(f"repo-request-{self.counter}.json", {
                "status": status, "source_manifest": self.cap(["a.txt", "b.txt"]),
                "scope_path": self.repo_scope, "baseline_dir": str(self.base), **kwargs})
            return workflow.transition(self.contract, "api", request, str(self.run / "api" / f"state-{len(events) + 1}.json"))

        repo_move("initialized")
        proof = self.evidence("env.runtime", "static", source=self.cap(["a.txt", "b.txt"]))
        repo_move("ready", preflight_path=self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof])))
        self.accept("a", "a.txt")
        self.accept("b", "b.txt")
        matrix = self.save("repo-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "slices a+b", "assertion": "whole criterion pending",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        with self.assertRaises((ValueError, TypeError)):
            repo_move("implemented", matrix_path=matrix)  # no slice gate supplied
        gate = self.gate()
        original_gate = Path(gate).read_text()
        bad_gate = json.loads(original_gate)
        bad_gate["artifact_hashes"][str(secret)] = workflow.sha(secret)
        Path(gate).write_text(json.dumps(bad_gate))
        with patch.object(state, "capture_open", wraps=state.capture_open) as capture:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                repo_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                          slice_authors={"a": "author-a", "b": "author-b"})
        self.assertNotIn(secret, [call.args[0] for call in capture.call_args_list])
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        Path(gate).write_text(original_gate)
        sealed_path = Path(next(path for path in bad_gate["artifact_hashes"] if path != str(secret)))
        saved_path = sealed_path.with_name(sealed_path.name + ".saved")
        check_seals = workflow.check_seals
        swapped = False

        def swap_sealed_file(seals, value, **kwargs):
            nonlocal swapped
            if seals == json.loads(original_gate)["artifact_hashes"] and not swapped:
                sealed_path.rename(saved_path)
                sealed_path.symlink_to(secret)
                swapped = True
            return check_seals(seals, value, **kwargs)

        try:
            with patch.object(workflow, "check_seals", side_effect=swap_sealed_file):
                with self.assertRaises((ValueError, OSError)):
                    repo_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                              slice_authors={"a": "author-a", "b": "author-b"})
        finally:
            if saved_path.exists():
                sealed_path.unlink()
                saved_path.rename(sealed_path)
        self.assertTrue(swapped)
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])
        with self.assertRaisesRegex(ValueError, "slice_authors must equal"):
            repo_move("implemented", matrix_path=matrix, slice_gate_path=gate, slice_authors={"a": "x"})
        event = repo_move("implemented", matrix_path=matrix, slice_gate_path=gate,
                          slice_authors={"a": "author-a", "b": "author-b"})
        self.assertEqual(gate, event["slice_gate_path"])
        (self.repo / "a.txt").write_text("late edit\n")
        with self.assertRaisesRegex(ValueError, "Slice gate is stale|stale|Source changed"):
            repo_move("pre-review-passed", matrix_path=matrix,
                      pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt", "b.txt"]))])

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

    def apply_scope_amendment(self, approved):
        (self.repo / "doc.txt").write_text("updated documentation\n")
        expanded = self.save("expanded-scope.json", ["a.txt", "b.txt", "doc.txt"])
        final = self.cap(state.scope_paths(expanded))
        amended_gate = str(self.run / "amended-gate.json")
        workflow.slice_gate(self.contract, "api", self.schedule, self.initial_repo, final, amended_gate, approved)
        self.assertEqual(["doc.txt"], state.load(amended_gate)["amended_paths"])
        pair = fixtures.LifecycleTests.repair_pair(self, "amend-repair")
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
            pair = fixtures.LifecycleTests.repair_pair(self, "gate-repair", action="gate-fix")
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
        fixtures.LifecycleTests.new_budget_run(self, "successor", predecessor=predecessor, run_group=run_group)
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
        fixtures.LifecycleTests.declare_store(self, store_root)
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
        fixtures.LifecycleTests.move(self, "initialized")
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
        fixtures.LifecycleTests.new_budget_run(self, "third", predecessor=parent, run_group=run_group)
        self.c["budget_continuity"][0].update(used_passes=1)
        self.save("contract.json", self.c)
        fixtures.LifecycleTests.move(self, "initialized")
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

    def start_repo_recovery(self, used_passes=0):
        (self.repo / ".gitignore").write_text("vendor/\n")
        (self.repo / "vendor").mkdir()
        self.dependency = self.repo / "vendor/library.js"
        self.dependency.write_text("dependency v1\n")
        (self.repo / "doc.txt").write_text("documentation before\n")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        self.c["telemetry_policy"] = {"repair_phase_required": True}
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
        self.old_gate_path = self.repo_gate("original-gate.json")[0]
        self.repo_matrix = self.save("repo-matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "both slices", "assertion": "whole criterion",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.repo_move("implemented", matrix_path=self.repo_matrix, slice_gate_path=self.old_gate_path,
                       slice_authors={"a": "author-a", "b": "author-b"}, original_agent_id="original-1")
        self.findings = [{
            "id": f"api-{index}", "file": name + ".txt", "line": 1, "severity": "Warning",
            "status": "new", "category": "Logic", "description": "output is incorrect",
            "recommendation": "repair the output", "failure_scenario": "wrong output returned",
            "verification_expectation": "inspect the corrected output", "criterion_ids": ["fix.ac-1"],
            "verification_kind": "static",
        } for index, name in enumerate(("a", "b"), 1)]
        self.repo_findings(1)
        for index in range(used_passes):
            phase_id = fixtures.LifecycleTests.repair_pair(self, f"prior-repair-{index}", action="review-fix")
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
        phase = fixtures.LifecycleTests.repair_pair(self, "approved-plan-gap")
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


class ParallelBatchTests(unittest.TestCase):
    """Shared-checkout write windows: stable start, attributed barrier, violations stop the line."""

    save, capture, artifact, evidence = (fixtures.LifecycleTests.save, fixtures.LifecycleTests.capture,
                                         fixtures.LifecycleTests.artifact, fixtures.LifecycleTests.evidence)
    cap, move_slice = SliceLifecycleTests.cap, SliceLifecycleTests.move_slice
    slice_matrix, slice_review = SliceLifecycleTests.slice_matrix, SliceLifecycleTests.slice_review

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def setUp(self):
        fixtures.LifecycleTests.setUp(self)
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.repo / name).write_text(name[0] + "0\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.c["workflow"] = "fix"
        item = lambda i, scope, deps, par: {
            "id": i, "title": i, "contributions": [{"criterion_id": "fix.ac-1", "part": "part " + i}],
            "write_scope": [scope], "depends_on": deps, "interfaces": [], "targeted_checks": [],
            "resources": [], "parallel_allowed": par}
        data = {"schema_version": 2, "run_id": "run-1", "repo": "api", "approved": True, "approved_by": "user",
                "approved_at": "2026-10-16T00:00:00Z", "max_parallel": 2,
                "cross_slice_criteria": ["fix.ac-1"],
                "slices": [item("a", "a.txt", [], True), item("b", "b.txt", [], True),
                           item("c", "c.txt", ["a", "b"], True)]}
        self.schedule = self.save("slices-approved.json", data)
        self.c["slice_schedules"] = {"api": {"path": self.schedule, "sha256": workflow.sha(self.schedule)}}
        self.save("contract.json", self.c)
        self.baselines = self.run / "batch-baselines"
        self.baselines.mkdir()
        base = self.cap([])
        self.bases = {k: base for k in "abc"}

    def start(self, members=("a", "b")):
        base = self.cap([])
        self.base_path = base
        self.bases = {k: base for k in "abc"}
        directory = self.run / "api" / "batches"
        number = len(list(directory.glob("batch-*-start.json"))) + 1 if directory.is_dir() else 1
        out = directory / f"batch-{number}-start.json"
        workflow.batch_start(self.contract, "api", self.schedule, list(members), base, str(self.baselines), [], str(out))
        return str(out)

    def barrier(self, start, statuses=None, members=("a", "b")):
        results = self.save("results.json", [{"slice_id": m, "agent_id": "agent-" + m,
                                               "status": (statuses or {}).get(m, "passed")} for m in members])
        number = state.load(start)["batch"]
        out = self.run / "api" / "batches" / f"batch-{number}-barrier.json"
        workflow.batch_barrier(self.contract, "api", self.schedule, start, self.cap([]), results, str(out))
        return str(out)

    def write(self, name, text):
        state.baseline(self.repo, self.baselines, name)
        (self.repo / name).write_text(text)

    def test_batch_refuses_two_owners_using_alternate_spellings(self):
        if not (self.repo / "A.TXT").exists():
            self.skipTest("filesystem distinguishes case")
        schedule = state.load(self.schedule)
        schedule["slices"][1]["write_scope"] = ["A.TXT"]
        self.save("slices-approved.json", schedule)
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        start = self.start()
        self.write("A.TXT", "a1\n")
        with self.assertRaisesRegex(ValueError, "several members own it"):
            self.barrier(start)

    def test_batch_barrier_does_not_read_excluded_inputs(self):
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        start = self.start()
        protected = self.repo / "private"
        protected.mkdir()
        source = protected / "input.json"
        source.write_text('{}')
        out = str(self.run / "api/batches/batch-1-barrier.json")
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.batch_barrier(self.contract, "api", self.schedule, str(source), self.bases["a"],
                                   str(source), out)
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            workflow.batch_barrier(self.contract, "api", self.schedule, start, self.bases["a"], str(source), out)

    def test_batch_start_rejects_symlinked_batch_directory(self):
        outside = self.root / "external-batches"
        outside.mkdir()
        (self.run / "api/batches").symlink_to(outside, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            self.start()
        self.assertEqual([], list(outside.iterdir()))

    def test_batch_start_rejects_directory_swapped_after_enumeration(self):
        outside = self.root / "external-batches"
        outside.mkdir()
        directory = self.run / "api/batches"
        batches = workflow.batches

        def swap_after_enumeration(*args, **kwargs):
            result = batches(*args, **kwargs)
            directory.symlink_to(outside, target_is_directory=True)
            return result

        with patch.object(workflow, "batches", side_effect=swap_after_enumeration):
            with self.assertRaises((ValueError, OSError)):
                self.start()
        self.assertEqual([], list(outside.iterdir()))

    def test_batch_barrier_rejects_symlinked_batch_directory_before_reading(self):
        outside = self.root / "external-batches"
        outside.mkdir()
        (outside / "batch-1-start.json").write_text('{}')
        directory = self.run / "api/batches"
        directory.symlink_to(outside, target_is_directory=True)
        load = state.load

        def guarded_load(path, *args, **kwargs):
            self.assertNotEqual(Path(path), directory / "batch-1-start.json", "External batch start was read")
            return load(path, *args, **kwargs)

        with patch.object(state, "load", side_effect=guarded_load):
            with self.assertRaises((ValueError, OSError)):
                workflow.batch_barrier(self.contract, "api", self.schedule,
                                       str(directory / "batch-1-start.json"), self.bases["a"],
                                       str(outside / "results.json"), str(directory / "batch-1-barrier.json"))

    def test_batch_barrier_accepts_allowed_inputs_with_exclusions(self):
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        start = self.start()
        barrier = self.barrier(start)
        self.assertEqual("closed", state.load(barrier)["status"])

    def test_slice_transition_rejects_barrier_with_excluded_seal(self):
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        private = self.repo / "private"
        secret = private / "secret"
        start = self.start()
        self.write("a.txt", "a1\n")
        self.write("b.txt", "b1\n")
        barrier_path = self.barrier(start)
        private.mkdir()
        secret.write_text("secret")
        barrier = state.load(barrier_path)
        barrier["artifact_hashes"][str(secret)] = workflow.sha(secret)
        Path(barrier_path).write_text(json.dumps(barrier))
        with patch.object(state, "capture_open", wraps=state.capture_open) as capture:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                self.move_slice("a", "implemented", ["a.txt"], author_agent_id="agent-a",
                                matrix_path=self.slice_matrix("a"), batch_barrier_path=barrier_path)
        self.assertNotIn(secret, [call.args[0] for call in capture.call_args_list])
        self.assertFalse((self.run / "api/slices/a/state-1.json").exists())

    def test_two_writers_one_window_then_independent_slice_lifecycles(self):
        start = self.start()
        self.write("a.txt", "a1\n")
        self.write("b.txt", "b1\n")
        barrier = self.barrier(start)
        record = state.load(barrier)
        self.assertEqual({"a": ["a.txt"], "b": ["b.txt"]}, record["owned"])
        self.assertEqual("closed", record["status"])
        for name in ("a", "b"):
            touched = [name + ".txt"]
            self.move_slice(name, "implemented", touched, author_agent_id="agent-" + name,
                            matrix_path=self.slice_matrix(name), batch_barrier_path=barrier)
        for name in ("a", "b"):
            touched = [name + ".txt"]
            self.move_slice(name, "pre-review-passed", touched,
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(touched))])
            self.move_slice(name, "reviewed", touched, review_path=self.slice_review(name, touched, 1))
            self.assertEqual("accepted", self.move_slice(name, "accepted", touched)["status"])
        # the dependent group is a separate, single-member batch-free group
        self.write("c.txt", "c1\n")
        self.bases_c = self.cap([])

    def test_unowned_change_is_a_recorded_violation_that_blocks_the_next_batch(self):
        start = self.start()
        self.write("a.txt", "a1\n")
        self.write("c.txt", "sneaky\n")
        with self.assertRaisesRegex(ValueError, "c.txt: no member owns it"):
            self.barrier(start)
        record = state.load(self.run / "api" / "batches" / "batch-1-barrier.json")
        self.assertEqual("violation", record["status"])
        with self.assertRaisesRegex(ValueError, "previous batch ended in a violation"):
            self.start()

    def test_head_movement_missing_baseline_and_incomplete_results_are_caught(self):
        start = self.start()
        (self.repo / "a.txt").write_text("a1\n")  # edited without a first-touch baseline
        with self.assertRaisesRegex(ValueError, "Missing first-touch record"):
            self.barrier(start)
        self.setUp()
        start = self.start()
        self.write("a.txt", "a1\n")
        self.git("commit", "-qam", "moved head")
        with self.assertRaisesRegex(ValueError, "git HEAD moved"):
            self.barrier(start)
        self.setUp()
        start = self.start()
        results = self.save("results.json", [{"slice_id": "a", "agent_id": "x", "status": "passed"}])
        with self.assertRaisesRegex(ValueError, "exactly every batch member"):
            workflow.batch_barrier(self.contract, "api", self.schedule, start, self.cap([]), results,
                                   str(self.run / "api" / "batches" / "batch-1-barrier.json"))

    def test_start_rules_group_membership_open_batch_and_predecessors(self):
        with self.assertRaisesRegex(ValueError, "exactly one computed schedule group"):
            self.start(("a", "c"))
        with self.assertRaisesRegex(ValueError, "exactly one computed schedule group"):
            self.start(("a",))
        start = self.start()
        directory = self.run / "api" / "batches"
        with self.assertRaisesRegex(ValueError, "still open"):
            workflow.batch_start(self.contract, "api", self.schedule, ["a", "b"], self.base_path,
                                 str(self.baselines), [], str(directory / "batch-2-start.json"))
        self.write("a.txt", "a1\n")
        self.barrier(start, statuses={"b": "interrupted"})
        self.assertEqual("closed-incomplete", state.load(directory / "batch-1-barrier.json")["status"])

    def test_parallel_group_needs_a_closed_barrier_and_exact_touched_files(self):
        with self.assertRaises((ValueError, TypeError)):
            self.write("a.txt", "a1\n")
            self.move_slice("a", "implemented", ["a.txt"], author_agent_id="agent-a",
                            matrix_path=self.slice_matrix("a"))  # no barrier supplied
        self.setUp()
        start = self.start()
        self.write("a.txt", "a1\n")
        self.write("b.txt", "b1\n")
        barrier = self.barrier(start, statuses={"b": "failed"})
        with self.assertRaisesRegex(ValueError, "closed barrier for exactly this group"):
            self.move_slice("a", "implemented", ["a.txt"], author_agent_id="agent-a",
                            matrix_path=self.slice_matrix("a"), batch_barrier_path=barrier)


class PredecessorProvenanceTests(unittest.TestCase):
    """First implementation may carry bytes accepted by a dependency, pinned to that dependency's state."""

    save, capture, artifact, evidence = (fixtures.LifecycleTests.save, fixtures.LifecycleTests.capture,
                                         fixtures.LifecycleTests.artifact, fixtures.LifecycleTests.evidence)
    cap, move_slice = SliceLifecycleTests.cap, SliceLifecycleTests.move_slice
    slice_matrix, slice_review = SliceLifecycleTests.slice_matrix, SliceLifecycleTests.slice_review

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def setUp(self):
        fixtures.LifecycleTests.setUp(self)
        for name in ("a.txt", "b.txt"):
            (self.repo / name).write_text(name[0] + "0\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.c["workflow"] = "fix"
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
        # Base captured before any acceptance: b's implementation must see a.txt's accepted bytes as foreign.
        base = self.cap([])
        self.bases = {k: base for k in "ab"}

    def accept_a(self):
        (self.repo / "a.txt").write_text("a1\n")
        self.move_slice("a", "implemented", ["a.txt"], author_agent_id="author-a",
                        matrix_path=self.slice_matrix("a"))
        self.move_slice("a", "pre-review-passed", ["a.txt"],
                        pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["a.txt"]))])
        self.move_slice("a", "reviewed", ["a.txt"], review_path=self.slice_review("a", ["a.txt"], 1))
        self.move_slice("a", "accepted", ["a.txt"])

    def binding(self, slice_id):
        path = workflow.history(self.run / "api" / "slices" / slice_id)[-1][1]
        return {"path": str(path), "sha256": workflow.sha(path)}

    def implement_b(self, **kwargs):
        (self.repo / "b.txt").write_text("b1\n")
        return self.move_slice("b", "implemented", ["b.txt"], author_agent_id="author-b",
                               matrix_path=self.slice_matrix("b"), **kwargs)

    def test_accepted_dependency_bytes_are_admitted_only_when_pinned(self):
        self.accept_a()
        data = self.implement_b(predecessor_states={"a": self.binding("a")})
        self.assertEqual(data["status"], "implemented")
        self.assertIn(str(Path(self.binding("a")["path"]).resolve()), data["artifact_hashes"])

    def test_unpinned_foreign_change_is_still_rejected(self):
        self.accept_a()
        with self.assertRaisesRegex(ValueError, "Changes outside"):
            self.implement_b()

    def test_predecessor_binding_must_match_current_state_bytes(self):
        self.accept_a()
        stale = {"path": self.binding("a")["path"], "sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "Predecessor state changed"):
            self.implement_b(predecessor_states={"a": stale})

    def test_predecessor_binding_must_cover_every_dependency_exactly(self):
        self.accept_a()
        with self.assertRaisesRegex(ValueError, "needs predecessor_states"):
            self.implement_b(predecessor_states={})
        with self.assertRaisesRegex(ValueError, "bind every dependency exactly"):
            self.implement_b(predecessor_states={"a": self.binding("a"), "x": self.binding("a")})

    def test_out_of_band_edit_after_acceptance_is_not_admitted(self):
        self.accept_a()
        (self.repo / "a.txt").write_text("a2\n")
        with self.assertRaisesRegex(ValueError, "Changes outside.*a.txt"):
            self.implement_b(predecessor_states={"a": self.binding("a")})

    def test_bound_provenance_carries_forward_to_later_transitions_without_rebinding(self):
        self.accept_a()
        self.implement_b(predecessor_states={"a": self.binding("a")})
        data = self.move_slice("b", "pre-review-passed", ["b.txt"],
                               pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))])
        self.assertEqual(data["status"], "pre-review-passed")
        self.assertEqual(data["predecessor_states"], {"a": self.binding("a")})

    def test_provenance_only_accompanies_the_first_implementation(self):
        self.accept_a()
        self.implement_b(predecessor_states={"a": self.binding("a")})
        with self.assertRaisesRegex(ValueError, "only accompanies the first implementation"):
            self.move_slice("b", "pre-review-passed", ["b.txt"],
                            pre_review_evidence_paths=[self.evidence("early.tests", source=self.cap(["b.txt"]))],
                            predecessor_states={"a": self.binding("a")})


if __name__ == "__main__":
    unittest.main()
