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




class ParallelBatchTests(unittest.TestCase):
    """Shared-checkout write windows: stable start, attributed barrier, violations stop the line."""

    save, capture, artifact, evidence = (fixtures.LifecycleFixture.save, fixtures.LifecycleFixture.capture,
                                         fixtures.LifecycleFixture.artifact, fixtures.LifecycleFixture.evidence)
    cap, move_slice = SliceLifecycleFixture.cap, SliceLifecycleFixture.move_slice
    slice_matrix, slice_review = SliceLifecycleFixture.slice_matrix, SliceLifecycleFixture.slice_review

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def setUp(self):
        fixtures.LifecycleFixture.setUp(self)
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

    def test_slice_transition_requires_confirmed_prepared_paths(self):
        start = self.start()
        script = str(SCRIPT.with_name("ship_artifacts.py"))
        touched = self.run / "api/a-touched.json"
        task = self.run / "tasks/a.json"
        subprocess.run([sys.executable, "-I", "-B", script, "init-task", "--contract", self.contract,
                        "--repo", "api", "--slice", "a", "--schedule", self.schedule,
                        "--touched", str(touched), "--baseline", str(self.baselines),
                        "--evidence-dir", str(self.run / "api/a-evidence"), "--out", str(task)],
                       check=True, capture_output=True)
        command = [sys.executable, "-I", "-B", script, "--task", str(task)]
        subprocess.run([*command, "begin-edit", "a.txt"], check=True, capture_output=True)
        (self.repo / "a.txt").write_text("a1\n")
        barrier = self.barrier(start)
        with self.assertRaisesRegex(ValueError, "confirmed changes"):
            self.move_slice("a", "implemented", ["a.txt"], author_agent_id="agent-a",
                            matrix_path=self.slice_matrix("a"), batch_barrier_path=barrier)
        subprocess.run([*command, "scope-check"], check=True, capture_output=True)
        result = self.move_slice("a", "implemented", ["a.txt"], author_agent_id="agent-a",
                                 matrix_path=self.slice_matrix("a"), batch_barrier_path=barrier)
        self.assertEqual("implemented", result["status"])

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

    save, capture, artifact, evidence = (fixtures.LifecycleFixture.save, fixtures.LifecycleFixture.capture,
                                         fixtures.LifecycleFixture.artifact, fixtures.LifecycleFixture.evidence)
    cap, move_slice = SliceLifecycleFixture.cap, SliceLifecycleFixture.move_slice
    slice_matrix, slice_review = SliceLifecycleFixture.slice_matrix, SliceLifecycleFixture.slice_review

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       check=True, capture_output=True)

    def setUp(self):
        fixtures.LifecycleFixture.setUp(self)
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
