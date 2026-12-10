"""Bind the actual source and accepted siblings before a slice author starts."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
from datetime import datetime, timezone
from unittest.mock import patch

from test_agent_review import SliceAgentReviewTests, workflow

path = Path(__file__).resolve().parents[2] / "lib/slice_author_binding.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_author_binding", path)
binding = importlib.util.module_from_spec(spec)
spec.loader.exec_module(binding)


class SliceAuthorBindingTests(SliceAgentReviewTests):
    def prepare_ready(self):
        self.repo_move("initialized", source_manifest=self.initial_repo)
        proof = self.evidence("env.runtime", "static", source=self.initial_repo)
        self.repo_move("ready", source_manifest=self.initial_repo, preflight_path=self.save(
            "preflight.json", self.artifact(status="passed", evidence_paths=[proof])))

    def test_records_accepted_sibling_and_refuses_unowned_or_stale_source(self):
        self.prepare_ready()
        self.accept("a", "a.txt")
        observed = binding.observe(self.contract, self.c, "api", "b", workflow=workflow)
        self.assertEqual({"a"}, set(observed["accepted_slices"]))
        (self.repo / "b.txt").write_text("unowned\n")
        with self.assertRaisesRegex(ValueError, "Unowned source changed"):
            binding.observe(self.contract, self.c, "api", "b", workflow=workflow)

        recovered = binding.observe(self.contract, self.c, "api", "b", workflow=workflow, allowed_touched=["b.txt"])
        self.assertTrue(binding.verify_historical(self.contract, self.c, "api", "b", recovered,
                        datetime.now(timezone.utc).isoformat(), workflow=workflow, allowed_touched=["b.txt"]))
        with self.assertRaisesRegex(ValueError, "Unowned source changed"):
            binding.verify_historical(self.contract, self.c, "api", "b", recovered,
                                      datetime.now(timezone.utc).isoformat(), workflow=workflow)
        (self.repo / "b.txt").write_text("b0\n")
        (self.repo / "a.txt").write_text("changed after acceptance\n")
        with self.assertRaisesRegex(ValueError, "Accepted slice source changed"):
            binding.observe(self.contract, self.c, "api", "b", workflow=workflow)

    def test_retry_paths_are_validated_before_capture(self):
        self.prepare_ready()
        with patch.object(workflow.state, "capture", side_effect=AssertionError("unexpected capture")):
            with self.assertRaisesRegex(ValueError, "outside the slice write scope"):
                binding.observe(self.contract, self.c, "api", "a", workflow=workflow, allowed_touched=["b.txt"])

    def test_historical_observation_binds_exact_accepted_sibling(self):
        self.prepare_ready()
        self.accept("a", "a.txt")
        observed = binding.observe(self.contract, self.c, "api", "b", workflow=workflow)
        at = datetime.now(timezone.utc).isoformat()
        paths = binding.verify_historical(self.contract, self.c, "api", "b", observed, at, workflow=workflow)
        self.assertIn(observed["accepted_slices"]["a"]["path"], paths)
        (self.repo / "a.txt").write_text("later change\n")
        self.assertEqual(paths, binding.verify_historical(self.contract, self.c, "api", "b", observed, at, workflow=workflow))
        forged = dict(observed)
        forged["accepted_slices"] = {}
        with self.assertRaisesRegex(ValueError, "accepted dependencies differ"):
            binding.verify_historical(self.contract, self.c, "api", "b", forged, at, workflow=workflow)

    def test_historical_observation_survives_later_repository_transition(self):
        self.prepare_ready()
        observed = binding.observe(self.contract, self.c, "api", "a", workflow=workflow)
        at = datetime.now(timezone.utc).isoformat()
        self.accept("a", "a.txt")
        self.accept("b", "b.txt")
        gate_path = self.gate("post-slices-gate.json")
        source = self.cap(["a.txt", "b.txt"])
        matrix = self.save("repo-matrix.json", self.artifact(criteria=[{"criterion_id": "fix.ac-1",
            "implementation": "both slices", "assertion": "whole criterion", "status": "unverified",
            "reason": "independent acceptance pending", "evidence_paths": []}]))
        self.repo_move("implemented", source_manifest=source, matrix_path=matrix, slice_gate_path=gate_path,
                       slice_authors={"a": "author-a", "b": "author-b"})
        self.assertTrue(binding.verify_historical(self.contract, self.c, "api", "a", observed, at, workflow=workflow))

    def test_base_projection_preserves_start_state_for_existing_and_new_files(self):
        self.prepare_ready()
        observed = binding.observe(self.contract, self.c, "api", "a", workflow=workflow)
        expected = workflow.state.capture(self.repo, ["a.txt", "new.txt"])
        (self.repo / "a.txt").write_text("author change\n")
        (self.repo / "new.txt").write_text("new content\n")
        projected = binding.project_base(observed, ["a.txt", "new.txt"], workflow=workflow)
        self.assertEqual(expected, projected)

    def test_initial_inventory_projects_existing_files_outside_initial_scope(self):
        value = {**self.c, "telemetry_policy": {"non_git_inventory_required": True}}
        initial = workflow.state.capture(self.repo, ["a.txt"])
        source = workflow.state.capture(self.repo, ["a.txt", "b.txt"])
        inventory = self.artifact(contract_sha256=workflow.sha(self.contract), source=source, baseline_dir=str(self.base))
        path = self.save("inventory-projection.json", inventory)
        digest = workflow.sha(path)
        events = [(1, Path("/unused"), {"non_git_inventory_path": path, "non_git_inventory_sha256": digest,
                                       "artifact_hashes": {path: digest}})]
        projected, sealed = binding.initial_projection(self.contract, value, "api", events, initial, source, workflow=workflow)
        self.assertEqual(source, projected)
        self.assertEqual([path], sealed)
        Path(path).write_text("{}")
        with self.assertRaisesRegex(ValueError, "inventory binding changed"):
            binding.initial_projection(self.contract, value, "api", events, initial, source, workflow=workflow)

    def test_base_projection_preserves_git_and_ignored_source_at_start(self):
        (self.repo / ".gitignore").write_text("a.ignored\n")
        (self.repo / "a.ignored").write_text("ignored baseline\n")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        schedule = json.loads(Path(self.schedule).read_text())
        schedule["slices"][0]["write_scope"] = ["a*", "new.txt"]
        Path(self.schedule).write_text(json.dumps(schedule))
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        workflow.state.baseline(self.repo, self.base, "a.ignored")
        self.repo_scope = self.save("repo-scope-git.json", ["a.txt", "b.txt", "a.ignored"])
        self.initial_repo = self.cap(["a.txt", "b.txt", "a.ignored"], "repo-initial-git.json")
        self.prepare_ready()
        observed = binding.observe(self.contract, self.c, "api", "a", workflow=workflow)
        at = datetime.now(timezone.utc).isoformat()
        self.assertTrue(binding.verify_historical(self.contract, self.c, "api", "a", observed, at, workflow=workflow))
        forged = dict(observed)
        forged["ambient_manifest"] = None
        with self.assertRaisesRegex(ValueError, "lacks its ambient manifest"):
            binding.verify_historical(self.contract, self.c, "api", "a", forged, at, workflow=workflow)
        paths = ["a.txt", "a.ignored", "new.txt"]
        expected = workflow.state.capture(self.repo, paths)
        for path in paths:
            (self.repo / path).write_text("author change\n")
        self.assertEqual(expected, binding.project_base(observed, paths, workflow=workflow))

    def test_git_slice_scope_does_not_walk_git_metadata(self):
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        schedule = json.loads(Path(self.schedule).read_text())
        schedule["slices"][0]["write_scope"] = ["**"]
        Path(self.schedule).write_text(json.dumps(schedule))
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.save("contract.json", self.c)
        self.initial_repo = self.cap(["a.txt", "b.txt"], "repo-initial-git.json")
        self.prepare_ready()
        git_info = os.stat(self.repo / ".git")
        original = os.scandir
        def guarded(path):
            if isinstance(path, int) and os.path.samestat(os.fstat(path), git_info):
                self.fail("Slice scope walker entered Git metadata")
            return original(path)
        with patch.object(os, "scandir", side_effect=guarded):
            observed = binding.observe(self.contract, self.c, "api", "a", workflow=workflow)
        self.assertEqual(["**"], observed["scope_coverage"])

    def test_slice_scope_excludes_run_histories_without_hiding_reserved_symlinks(self):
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
        self.assertFalse(any(path.startswith("plans/.fix-runs/") for path in paths))
        with self.assertRaisesRegex(ValueError, "reserved workflow history"):
            workflow.slice_capture_paths(value, "api", ["plans/.fix-runs/run-1/**"])
        legacy = root / "custom-run"
        legacy.mkdir()
        (legacy / "history.json").write_text("mutable history")
        value["_contract_path"] = str(legacy / "contract.json")
        self.assertNotIn("custom-run/history.json", workflow.slice_capture_paths(value, "api", ["**"]))

    def test_phase_and_dispatch_recheck_slice_source_after_repository_lock(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True,
            "agent_implementation_required": True, "agent_slice_implementation_required": True}
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.prepare_ready()
        role = self.project / ".codex/agents/implementer.toml"
        role.write_text('name = "implementer"\ndeveloper_instructions = "Implement"\n')
        self.response.write_text('{"status":"blocked","reason":"fixture"}')
        phase = binding_phase()
        phase.start(self.project, self.contract, "slice-author-a", "implement", "api", "codex",
                    str(self.executable), "Implement slice a", phase_fields={"slice_id": "a"})
        started = workflow.guarded_load(self.run / "telemetry/slice-author-a-start.json", self.c)
        self.assertEqual("a", started["slice_author_source"]["slice_id"])
        task = phase.agent_operation.load_task(self.run / "operations", "slice-author-a")
        phase.agent_operation.verify_repair_source(task)
        (self.repo / "a.txt").write_text("unrecorded change\n")
        with self.assertRaises(ValueError):
            phase.agent_operation.verify_repair_source(task)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observation = phase.agent_operation.inspect(self.run / "operations", "slice-author-a")
            if observation["status"] not in {"absent", "running", "uncertain"}:
                break
            time.sleep(.05)
        self.assertNotIn(observation["status"], {"absent", "running", "uncertain"})
        self.assertEqual("recorded", phase.finish(self.project, self.contract, "slice-author-a", status="blocked")["status"])

    def test_waiting_author_is_not_dispatched_after_source_changes(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True,
            "agent_implementation_required": True, "agent_slice_implementation_required": True}
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
            "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8, "slice_review_fix_limit": 5,
            "gate_fix_limit": 3, "technical_retries": 1, "deadline_seconds": 86400}
        self.save("contract.json", self.c)
        self.prepare_ready()
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        marker = self.project / "host-dispatched"
        text = self.executable.read_text().replace('sys.stdin.read()\n',
            'sys.stdin.read()\npathlib.Path(' + repr(str(marker)) + ').touch()\n')
        self.executable.write_text(text)
        phase = binding_phase()
        journal = phase.agent_operation.operation_journal
        locks = journal.repository_locks.paths([str(self.repo)], write=True)
        held = journal.acquire_repository_locks(locks)
        try:
            phase.start(self.project, self.contract, "waiting-slice-author", "implement", "api", "codex",
                        str(self.executable), "Implement slice a", phase_fields={"slice_id": "a"})
            (self.repo / "a.txt").write_text("unrecorded change\n")
        finally:
            for fd in reversed(held):
                os.close(fd)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observation = phase.agent_operation.inspect(self.run / "operations", "waiting-slice-author")
            if observation["status"] not in {"absent", "running", "uncertain"}:
                break
            time.sleep(.05)
        self.assertNotIn(observation["status"], {"absent", "running", "uncertain", "result", "recovered-result"})
        self.assertFalse(marker.exists())

    def test_slice_policy_requires_bound_author_and_independent_reviewer(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_slice_implementation_required": True}
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "operation-bound implementer and reviewer"):
            workflow.contract(self.contract)
        self.c["telemetry_policy"]["agent_implementation_required"] = True
        self.c["telemetry_policy"]["agent_review_required"] = True
        self.save("contract.json", self.c)
        self.assertTrue(workflow.contract(self.contract)["telemetry_policy"]["agent_slice_implementation_required"])


def binding_phase():
    source = Path(__file__).resolve().parents[2] / "lib/agent_phase.py"
    spec = importlib.util.spec_from_file_location("ship_test_slice_author_phase", source)
    phase = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(phase)
    return phase
