"""Unsliced Git setup binds and preserves the complete permitted initial worktree."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from test_autonomous_setup import AutonomousSetupTests, setup
from lifecycle_context import workflow


class GitWorktreeSetupTests(AutonomousSetupTests):
    def test_phase_start_preserves_latest_previously_protected_content(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text("generated.log\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        initial = workflow.history(self.run / "api")[0][2]
        self.base, self.scope = Path(initial["baseline_dir"]), initial["scope_path"]
        generated = self.repo / "generated.log"
        generated.write_text("first protected version\n")
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        ready_path, ready = workflow.history(self.run / "api")[-1][1:]
        self.assertEqual(["generated.log"], ready["git_worktree_protected_paths"])
        generated.write_text("latest protected version\n")
        identifier = "auto-implement-" + workflow.guarded_sha(ready_path, workflow.contract(self.contract))
        phase = setup.implementation.phase.helper(self.project, self.contract, identifier, "phase-start", {
            "phase": "implement", "repo": "api", "previous_state_path": str(ready_path),
            "previous_state_sha256": workflow.guarded_sha(ready_path, workflow.contract(self.contract))})
        record = phase["author_git_source"]
        baseline = json.loads(Path(record["protection"]["path"]).read_text())["baseline_dir"]
        self.assertEqual("latest protected version\n", (Path(baseline) / "generated.log").read_text())
        self.assertEqual("latest protected version\n", generated.read_text())

    def test_fifo_created_after_initialization_is_recorded_as_protected(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        initial = workflow.history(self.run / "api")[0][2]
        self.base, self.scope = Path(initial["baseline_dir"]), initial["scope_path"]
        os.mkfifo(self.repo / "runtime.fifo")
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        ready = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(["runtime.fifo"], ready["git_worktree_protected_paths"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_ignored_output_is_protected_without_blocking_ready(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text("generated.log\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        initial = workflow.history(self.run / "api")[0][2]
        self.base, self.scope = Path(initial["baseline_dir"]), initial["scope_path"]
        generated = self.repo / "generated.log"
        generated.write_text("test output\n")
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        ready = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(["generated.log"], ready["git_worktree_protected_paths"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        task = self.run / "task.json"
        helper = str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py")
        prepared = subprocess.run([sys.executable, "-I", "-B", helper, "init-task", "--contract", self.contract,
            "--repo", "api", "--touched", ready["scope_path"], "--baseline", ready["baseline_dir"],
            "--evidence-dir", str(self.run / "evidence"), "--out", str(task), "--scope-file", ready["scope_path"],
            "--source-scope", ready["source_scope_path"]], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        touched = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "begin-edit", "generated.log"],
                                 cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, touched.returncode)
        self.assertIn("unresolved user work", touched.stderr)
        self.assertEqual("test output\n", generated.read_text())

    def test_unscoped_git_fifo_is_observed_without_blocking_setup(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        os.mkfifo(self.repo / "runtime.fifo")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        initial = workflow.history(self.run / "api")[0][2]
        record = json.loads(Path(initial["git_worktree_inventory_path"]).read_text())
        self.assertEqual("special", record["source"]["files"]["runtime.fifo"]["kind"])
        self.base, self.scope = Path(initial["baseline_dir"]), initial["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        ready = workflow.history(self.run / "api")[-1][2]
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        (self.repo / "runtime.fifo").unlink()
        os.mkfifo(self.repo / "runtime.fifo")
        with self.assertRaises(ValueError):
            workflow.fresh_non_git_inventory(workflow.contract(self.contract), "api", ready)

    def test_first_touch_refuses_user_change_after_initialization(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        user_file = self.repo / "ignored.txt"
        user_file.write_text("original user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        initial = workflow.history(self.run / "api")[0][2]
        task = self.run / "task.json"
        helper = str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py")
        command = [sys.executable, "-I", "-B", helper, "init-task", "--contract", self.contract,
                   "--repo", "api", "--touched", initial["scope_path"], "--baseline", initial["baseline_dir"],
                   "--evidence-dir", str(self.run / "evidence"), "--out", str(task), "--scope-file", initial["scope_path"],
                   "--source-scope", initial["source_scope_path"]]
        prepared = subprocess.run(command, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        user_file.write_text("new user work\n")
        touched = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "begin-edit", "ignored.txt"],
                                 cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, touched.returncode)
        self.assertIn("changed after its recorded state", touched.stderr)
        self.assertEqual("new user work\n", user_file.read_text())
        self.assertEqual("original user work\n", (Path(initial["baseline_dir"]) / "ignored.txt").read_text())

    def test_git_capture_keeps_tracked_history_files_and_reserved_symlinks(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        reserved = self.repo / "plans/.fix-runs"
        reserved.mkdir(parents=True)
        (reserved / "tracked.txt").write_text("tracked user file\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", "source.txt", "plans/.fix-runs/tracked.txt"], check=True)
        (reserved / "untracked.json").write_text("runtime history\n")
        other = self.root / "other-runs"
        other.mkdir()
        (self.repo / "plans/.ship-runs").symlink_to(other, target_is_directory=True)
        captured = workflow.state.capture(self.repo, ["source.txt"], excludes=["plans/.fix-runs"])
        self.assertIn("plans/.fix-runs/tracked.txt", captured["files"])
        self.assertNotIn("plans/.fix-runs/untracked.json", captured["files"])
        self.assertEqual("symlink", captured["files"]["plans/.ship-runs"]["kind"])
        explicit = workflow.state.capture(self.repo, ["plans/.fix-runs/untracked.json"], excludes=["plans/.fix-runs"])
        self.assertIn("plans/.fix-runs/untracked.json", explicit["files"])
        excluded = workflow.state.capture(self.repo, ["source.txt"], excludes=["plans/.fix-runs"], read_excludes=["plans/.ship-runs"])
        self.assertNotIn("plans/.fix-runs/untracked.json", excluded["files"])

    def test_git_project_can_store_its_active_run_inside_the_repository(self):
        self.repo = self.project
        self.source = self.repo / "source.txt"
        self.source.write_text("before\n")
        tracked = self.repo / "plans/.fix-runs/previous/keep.txt"
        tracked.parent.mkdir(parents=True)
        tracked.write_text("tracked user content\n")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "--", "source.txt", "plans/.fix-runs/previous/keep.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "fixture"], check=True, capture_output=True)
        self.run = self.repo / "plans/.fix-runs/inside-project"
        self.run.mkdir(parents=True)
        elsewhere = self.root / "external-history-link-target"
        elsewhere.mkdir()
        (self.repo / "plans/.ship-runs").symlink_to(elsewhere, target_is_directory=True)
        self.c["run_id"] = self.run.name
        self.c["repo_paths"]["api"] = str(self.repo)
        self.c["read_excludes"] = {"api": ["plans/.fix-runs/secret"]}
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.contract = self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": "2026-01-01T00:00:00Z", "description": "Fix the original scenario"})
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertIn("plans/.fix-runs", event["excludes"])
        self.assertNotIn("plans/.ship-runs", event["excludes"])
        self.assertEqual("tracked user content\n", (Path(event["baseline_dir"]) / "plans/.fix-runs/previous/keep.txt").read_text())
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        self.capture = lambda name: self.save(name, workflow.state.capture(self.repo, ["source.txt"], excludes=event["excludes"]))
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        ready = workflow.history(self.run / "api")[-1][2]
        observation = Path(ready["git_worktree_observation_path"])
        original_observation = observation.read_bytes()
        observation.write_text("{}")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")
        observation.write_bytes(original_observation)
        tracked.write_text("updated user content\n")
        with self.assertRaises(ValueError):
            workflow.fresh_non_git_inventory(workflow.contract(self.contract), "api", ready)
        self.assertEqual("updated user content\n", tracked.read_text())

    def test_setup_seals_git_inventory_and_preserves_ignored_user_work(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        (self.repo / "ignored.txt").write_text("original user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        initial = workflow.history(self.run / "api")[0][2]
        path = initial["git_worktree_inventory_path"]
        record = json.loads(Path(path).read_text())
        self.assertEqual("git-worktree-v1", record["kind"])
        backup = Path(record["baseline_dir"]) / "ignored.txt"
        self.assertEqual("original user work\n", backup.read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        backup.write_text("tampered\n")
        with self.assertRaises(ValueError):
            workflow.validate_git_worktree_inventory(path, workflow.contract(self.contract), "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitWorktreeSetupTests(name) for name in
        ("test_setup_seals_git_inventory_and_preserves_ignored_user_work",
         "test_git_project_can_store_its_active_run_inside_the_repository",
         "test_git_capture_keeps_tracked_history_files_and_reserved_symlinks",
         "test_first_touch_refuses_user_change_after_initialization",
         "test_ignored_output_is_protected_without_blocking_ready",
         "test_unscoped_git_fifo_is_observed_without_blocking_setup",
         "test_fifo_created_after_initialization_is_recorded_as_protected",
         "test_phase_start_preserves_latest_previously_protected_content"))
