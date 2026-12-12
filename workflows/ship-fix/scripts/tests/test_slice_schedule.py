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


class SliceScheduleTests(SliceLifecycleFixture, unittest.TestCase):
    def test_slice_scope_does_not_walk_git_metadata(self):
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True, capture_output=True)
        git_info = os.stat(self.repo / ".git")
        original = os.scandir
        def guarded(path):
            if isinstance(path, int) and os.path.samestat(os.fstat(path), git_info):
                self.fail("Slice scope walker entered Git metadata")
            return original(path)
        with patch.object(os, "scandir", side_effect=guarded):
            paths = workflow.slice_capture_paths(self.c, "api", ["**"])
        self.assertIn("a.txt", paths)
        self.assertFalse(any(path.startswith(".git/") for path in paths))

    def test_slice_scope_skips_run_histories_but_observes_reserved_symlinks(self):
        root = self.root / "nested-project"
        run = root / "plans/.fix-runs/run-1"
        (run / "telemetry").mkdir(parents=True)
        (run / "telemetry/state.json").write_text("mutable history")
        (root / "source.py").write_text("source")
        (root / "plans/.ship-runs").symlink_to(root / "unrelated", target_is_directory=True)
        value = {"repo_paths": {"api": str(root)}, "read_excludes": {}, "_contract_path": str(run / "contract.json")}
        paths = workflow.slice_capture_paths(value, "api", ["**"])
        self.assertIn("source.py", paths)
        self.assertIn("plans/.ship-runs", paths)
        self.assertEqual(["plans/.ship-runs"], workflow.slice_capture_paths(value, "api", ["plans/.ship-runs"]))
        self.assertFalse(any(path.startswith("plans/.fix-runs/") for path in paths))
        with self.assertRaisesRegex(ValueError, "reserved workflow history"):
            workflow.slice_capture_paths(value, "api", ["plans/.fix-runs/run-1/**"])
        legacy = root / "custom-run"
        legacy.mkdir()
        (legacy / "history.json").write_text("mutable history")
        value["_contract_path"] = str(legacy / "contract.json")
        self.assertNotIn("custom-run/history.json", workflow.slice_capture_paths(value, "api", ["**"]))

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

    def test_slice_only_review_base_rejects_unrecorded_blocked_edit(self):
        self.assert_slice_only_blocked_source_is_rejected("foreign WIP\n")

    def test_slice_only_review_base_rejects_unrecorded_reversion(self):
        self.assert_slice_only_blocked_source_is_rejected("a0\n")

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

    def test_late_deliverable_requires_final_review_gates_and_completion(self):
        directory = self.root.resolve() / "store"
        fixtures.LifecycleFixture.declare_store(self, directory)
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
        import test_autonomous_slice
        selected = test_autonomous_slice.slices.next_action(self.contract, self.c, "api", workflow=workflow)
        self.assertEqual("accept", selected["action"])
        decision_path = Path(decision)
        original_decision = decision_path.read_bytes()
        decision_path.write_bytes(original_decision + b" ")
        try:
            with self.assertRaises(ValueError):
                test_autonomous_slice.slices.next_action(self.contract, self.c, "api", workflow=workflow)
        finally:
            decision_path.write_bytes(original_decision)
        from unittest.mock import patch
        accept = test_autonomous_slice.slices.__file__.replace("autonomous_slice.py", "autonomous_slice_accept.py")
        import importlib.util
        spec = importlib.util.spec_from_file_location("test_accept_decision", accept)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        def transition(project, command, *args):
            options = dict(zip(args[::2], args[1::2]))
            return workflow.slice_transition(str(options["--contract"]), options["--repo"], options["--slice"],
                                             options["--schedule"], str(options["--file"]), str(options["--out"]))
        with patch.object(module.repository_review, "helper", side_effect=transition):
            self.assertEqual("accepted", module.advance(self.root, self.contract, "api", "a")["status"])
        self.accept("b", "b.txt")
        self.assertEqual("slice-gate", test_autonomous_slice.slices.next_action(
            self.contract, self.c, "api", workflow=workflow)["action"])
        self.gate()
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


if __name__ == "__main__":
    unittest.main()
