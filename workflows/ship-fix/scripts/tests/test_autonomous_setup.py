"""Exercise scoped autonomous initialization with real setup and lifecycle helpers."""

import importlib.util
from datetime import datetime, timedelta, timezone
import json
import subprocess
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow
from test_autonomous_implementation import author_script


LIB = Path(__file__).resolve().parents[2] / "lib"
spec = importlib.util.spec_from_file_location("test_autonomous_setup", LIB / "autonomous_setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class AutonomousSetupTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.root, self.run = self.root.resolve(), self.run.resolve()
        self.contract = str(Path(self.contract).resolve())
        self.project = self.root / "project"
        (self.project / ".agents/workflows").mkdir(parents=True)
        (self.project / ".agents/workflows/ship-fix").symlink_to(LIB.parent, target_is_directory=True)
        self.c["autonomy"] = {"approved_by": "user", "user_authorization": "Run autonomously",
                              "approved_at": "2026-01-01T00:00:00Z", "review_fix_limit": 8,
                              "slice_review_fix_limit": 5, "gate_fix_limit": 3,
                              "technical_retries": 3, "deadline_seconds": 86400}
        self.c["telemetry_policy"] = {"repair_phase_required": True, "agent_review_required": True,
            "agent_implementation_required": True, "agent_repair_required": True, "agent_gate_repair_required": True,
            "agent_checker_required": True, "agent_plan_gap_required": True}
        self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": "2026-01-01T00:00:00Z", "description": "Fix the original scenario"})

    def descriptor(self, **overrides):
        record = {"schema_version": 1, "run_id": self.run.name, "repo": "api",
                  "contract_sha256": workflow.sha(self.contract), "scope": ["source.txt"],
                  "source_scope": ["source.txt"], "excludes": []}
        record.update(overrides)
        path = setup.descriptor_path(self.contract, "api")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
        return path

    def advance(self):
        return setup.advance(self.project, self.contract, "api", "codex", sys.executable, verify_models=False)

    def test_initialization_records_scope_and_audits_descriptor(self):
        path = self.descriptor()
        result = self.advance()
        self.assertEqual("initialized", result["status"])
        self.assertEqual(result["state_path"], self.advance()["state_path"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertEqual(["source.txt"], event["source_scope"])
        self.assertEqual(workflow.sha(path), event["artifact_hashes"][str(path)])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        path.write_text(path.read_text() + " ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_non_git_initialization_preserves_complete_user_work(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        result = self.advance()
        self.assertEqual("initialized", result["status"])
        event = workflow.history(self.run / "api")[-1][2]
        baseline = Path(event["baseline_dir"])
        self.assertEqual("user work\n", (baseline / "existing-user-work.txt").read_text())
        self.assertEqual(workflow.sha(event["non_git_inventory_path"]), event["non_git_inventory_sha256"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        inventory_path = Path(event["non_git_inventory_path"])
        inventory_path.write_bytes(inventory_path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_non_git_initialization_preserves_inherited_exclusion(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        private = self.repo / "private"
        private.mkdir()
        (private / "secret").write_text("excluded")
        self.descriptor()
        policy = ((str(self.repo), ("private",)),)
        result = setup.advance(self.project, self.contract, "api", "codex", sys.executable, verify_models=False,
                               inherited_policy=policy, expected_contract_sha256=workflow.sha(self.contract))
        self.assertEqual("initialized", result["status"])
        event = workflow.history(self.run / "api")[-1][2]
        inventory = json.loads(Path(event["non_git_inventory_path"]).read_text())
        self.assertNotIn("private/secret", json.dumps(inventory))
        self.assertFalse((Path(event["baseline_dir"]) / "private").exists())

    def test_setup_helper_preserves_active_controller_binding(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        private = self.repo / "private"
        private.mkdir()
        (private / "secret").write_text("excluded")
        self.descriptor()
        policy = ((str(self.repo), ("private",)),)
        expected = workflow.sha(self.contract)
        with setup.runtime.state.controller_binding.scope(self.contract, policy, expected):
            result = setup.advance(self.project, self.contract, "api", "codex", sys.executable,
                                   verify_models=False, inherited_policy=policy,
                                   expected_contract_sha256=expected)
        self.assertEqual("initialized", result["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertFalse((Path(event["baseline_dir"]) / "private").exists())

    def assert_helper_rejects_replaced_contract(self, command):
        self.descriptor()
        private = self.repo / "private"
        private.mkdir()
        (private / "secret").write_text("excluded")
        policy = ((str(self.repo), ("private",)),)
        selected_hash = workflow.sha(self.contract)
        real_helper = setup.review.helper
        reached = []

        def replace_before_helper(project, *args, **kwargs):
            if args[0] == command:
                reached.append(command)
                path = Path(self.contract)
                path.write_bytes(path.read_bytes() + b" ")
            return real_helper(project, *args, **kwargs)

        with patch.object(setup.review, "helper", side_effect=replace_before_helper):
            with self.assertRaisesRegex(ValueError, "Helper contract changed"):
                setup.advance(self.project, self.contract, "api", "codex", sys.executable, verify_models=False,
                              inherited_policy=policy, expected_contract_sha256=selected_hash)
        self.assertEqual([command], reached)
        self.assertFalse((self.run / "api" / "state-1.json").exists())
        if command == "validate-run":
            self.assertFalse((self.run / "telemetry").exists())

    def test_setup_validation_rejects_contract_replaced_before_helper(self):
        self.assert_helper_rejects_replaced_contract("validate-run")

    def test_initial_transition_rejects_contract_replaced_before_helper(self):
        self.assert_helper_rejects_replaced_contract("transition")

    def test_model_sync_refuses_replaced_selected_contract(self):
        expected = workflow.sha(self.contract)
        Path(self.contract).write_bytes(Path(self.contract).read_bytes() + b" ")
        with patch.object(setup.review.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "Runtime contract changed"):
                setup.review.ensure_models(self.project, Path(self.contract), "codex",
                                           inherited_policy=((str(self.repo), ("private",)),),
                                           expected_contract_sha256=expected)
        run.assert_not_called()

    def test_non_git_project_can_store_its_active_run_inside_the_repository(self):
        self.repo = self.project
        self.source = self.repo / "source.txt"
        self.source.write_text("before\n")
        self.run = self.repo / "plans/.fix-runs/inside-project"
        self.run.mkdir(parents=True)
        self.c["run_id"] = self.run.name
        self.c["repo_paths"]["api"] = str(self.repo)
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.contract = self.save("contract.json", self.c)
        self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repos": ["api"],
                               "started_at": "2026-01-01T00:00:00Z", "description": "Fix the original scenario"})
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_inventory_policy_preserves_unborn_git_repository_behavior(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertEqual("git", event["source_repository_kind"])
        self.assertNotIn("non_git_inventory_path", event)
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_history_cannot_drop_the_required_non_git_inventory(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        path, event = workflow.history(self.run / "api")[-1][1:]
        inventory_path = event.pop("non_git_inventory_path")
        event.pop("non_git_inventory_sha256")
        event["artifact_hashes"].pop(inventory_path)
        path.write_text(json.dumps(event))
        with self.assertRaisesRegex(ValueError, "inventory is missing"):
            workflow.validate_history(self.contract, "api")

    def test_inventory_policy_cannot_be_bypassed_by_direct_initialization(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        with self.assertRaisesRegex(ValueError, "requires an autonomous scope descriptor"):
            self.move("initialized")
        self.assertFalse(workflow.history(self.run / "api"))

    def test_non_git_history_audits_full_observations_without_reopening_live_source(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        ready_path, ready = workflow.history(self.run / "api")[-1][1:]
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        contract = workflow.contract(self.contract)
        workflow.fresh_non_git_inventory(contract, "api", ready)
        outside.write_text("later user work\n")
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        with self.assertRaisesRegex(ValueError, "source states differ"):
            workflow.fresh_non_git_inventory(contract, "api", ready)
        observation = Path(ready["non_git_observation_path"])
        observation.write_bytes(observation.read_bytes() + b" ")
        ready["artifact_hashes"][str(observation)] = workflow.sha(observation)
        ready_path.write_text(json.dumps(ready))
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_non_git_unregistered_new_file_cannot_reach_ready(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        outside = self.repo / "outside.txt"
        outside.write_text("unregistered new file\n")
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        with self.assertRaisesRegex(ValueError, "Unregistered non-Git source changes"):
            self.move("ready", preflight_path=preflight)
        self.assertEqual("unregistered new file\n", outside.read_text())
        self.assertEqual("initialized", workflow.history(self.run / "api")[-1][2]["status"])

    def test_non_git_unregistered_changes_can_be_recorded_as_blocked_without_waiver(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        outside = self.repo / "outside.txt"
        outside.write_text("unregistered new file\n")
        with self.assertRaisesRegex(ValueError, "Unregistered non-Git source changes"):
            self.move("blocked", reason="inspect unregistered changes", non_git_unowned_paths=[])
        self.move("blocked", reason="inspect unregistered changes", non_git_unowned_paths=["outside.txt"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertEqual("blocked", event["status"])
        self.assertEqual(["outside.txt"], event["non_git_unowned_paths"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual("unregistered new file\n", outside.read_text())

    def test_non_git_existing_user_work_cannot_be_changed_outside_scope(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        outside.write_text("unregistered edit\n")
        with self.assertRaisesRegex(ValueError, "Unregistered non-Git source changes"):
            self.move("implemented", original_agent_id="writer")
        self.assertEqual("unregistered edit\n", outside.read_text())
        self.assertEqual("user work\n", (self.base / "existing-user-work.txt").read_text())
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])

    def test_non_git_author_cannot_silently_leave_an_unregistered_file(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        executable = self.project / "codex"
        injection = '(pathlib.Path(task["repo_path"]) / "outside.txt").write_text("unregistered edit\\n")\n'
        executable.write_text(author_script().replace('call("begin-edit", "source.txt")\n',
                                                      injection + 'call("begin-edit", "source.txt")\n', 1))
        executable.chmod(0o755)
        args = (self.project, self.contract, "api", "codex", str(executable))
        deadline = time.monotonic() + 300
        result = setup.implementation.advance(*args, verify_models=False)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = setup.implementation.advance(*args, verify_models=False)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Implementation technical retries exhausted", result["reason"])
        self.assertEqual(["outside.txt"], result["unregistered_paths"])
        self.assertEqual("unregistered edit\n", (self.repo / "outside.txt").read_text())
        self.assertEqual("ready", workflow.history(self.run / "api")[-1][2]["status"])

    def test_non_git_deleted_user_file_is_detected_and_original_is_preserved(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        outside.unlink()
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        with self.assertRaisesRegex(ValueError, "Unregistered non-Git source changes"):
            self.move("ready", preflight_path=preflight)
        self.assertEqual("user work\n", (self.base / "existing-user-work.txt").read_text())
        self.assertFalse(outside.exists())

    def test_non_git_first_touch_uses_full_snapshot_for_existing_user_work(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        task = self.run / "task.json"
        evidence = self.run / "evidence"
        helper = str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py")
        command = [sys.executable, "-I", "-B", helper, "init-task", "--contract", self.contract,
                   "--repo", "api", "--touched", event["scope_path"], "--baseline", event["baseline_dir"],
                   "--evidence-dir", str(evidence), "--out", str(task), "--scope-file", event["scope_path"],
                   "--source-scope", event["source_scope_path"]]
        prepared = subprocess.run(command, cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        touched = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task),
                                  "begin-edit", "existing-user-work.txt"], cwd=self.project,
                                 capture_output=True, text=True)
        self.assertEqual(0, touched.returncode, touched.stderr)
        outside.write_text("author change\n")
        self.assertEqual("user work\n", (Path(event["baseline_dir"]) / "existing-user-work.txt").read_text())

    def test_non_git_author_can_extend_scope_without_losing_existing_user_work(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        executable = self.project / "codex"
        injection = ('call("begin-edit", "existing-user-work.txt")\n'
                     '(pathlib.Path(task["repo_path"]) / "existing-user-work.txt").write_text("author change\\n")\n')
        executable.write_text(author_script().replace('call("begin-edit", "source.txt")\n',
                                                      injection + 'call("begin-edit", "source.txt")\n', 1))
        executable.chmod(0o755)
        args = (self.project, self.contract, "api", "codex", str(executable))
        result = setup.implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 120
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = setup.implementation.advance(*args, verify_models=False)
        self.assertEqual("implemented", result["status"], result)
        self.assertEqual("author change\n", outside.read_text())
        self.assertEqual("user work\n", (self.base / "existing-user-work.txt").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_non_git_first_touch_records_a_missing_initial_file(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        self.source.unlink()
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        task = self.run / "task.json"
        helper = str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py")
        prepared = subprocess.run([sys.executable, "-I", "-B", helper, "init-task", "--contract", self.contract,
                   "--repo", "api", "--touched", event["scope_path"], "--baseline", event["baseline_dir"],
                   "--evidence-dir", str(self.run / "evidence"), "--out", str(task), "--scope-file", event["scope_path"],
                   "--source-scope", event["source_scope_path"]], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        touched = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "begin-edit", "source.txt"],
                                 cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, touched.returncode, touched.stderr)
        marker = workflow.state.baseline_marker_directory(event["baseline_dir"]) / (workflow.state.digest("source.txt") + ".json")
        self.assertEqual({"kind": "missing"}, json.loads(marker.read_text())["state"])

    def test_non_git_adopts_existing_edits_with_original_baselines(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        old = self.repo / "existing-user-work.txt"
        old.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        task = self.run / "task.json"
        helper = str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py")
        prepared = subprocess.run([sys.executable, "-I", "-B", helper, "init-task", "--contract", self.contract,
                   "--repo", "api", "--touched", event["scope_path"], "--baseline", event["baseline_dir"],
                   "--evidence-dir", str(self.run / "evidence"), "--out", str(task), "--scope-file", event["scope_path"],
                   "--source-scope", event["source_scope_path"]], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        collision = Path(event["baseline_dir"]) / "collision.txt"
        collision.write_text("unowned baseline\n")
        (self.repo / "collision.txt").write_text("new content\n")
        refused = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "adopt-edit",
                                  "collision.txt"], cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, refused.returncode)
        self.assertEqual("unowned baseline\n", collision.read_text())
        (self.repo / "collision.txt").unlink()
        old.write_text("changed work\n")
        (self.repo / "new-file.txt").write_text("new content\n")
        original_task = task.read_bytes()
        narrow_task = json.loads(original_task)
        narrow_task["write_scope"] = ["source.txt"]
        task.write_text(json.dumps(narrow_task))
        rejected = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "scope-check", "--reconcile"],
                                  cwd=self.project, capture_output=True, text=True)
        self.assertNotEqual(0, rejected.returncode)
        self.assertIn("cannot extend write_scope", rejected.stderr)
        task.write_bytes(original_task)
        observed = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "scope-check", "--reconcile"],
                                  cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, observed.returncode, observed.stderr)
        report = json.loads(observed.stdout)
        self.assertEqual(["existing-user-work.txt", "new-file.txt"], report["unowned_paths"])
        self.assertEqual("user work\n", (Path(event["baseline_dir"]) / old.name).read_text())
        adopted = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "adopt-edit",
                                  "existing-user-work.txt", "new-file.txt"], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, adopted.returncode, adopted.stderr)
        for command in ("adopt-edit", "begin-edit"):
            repeated = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), command,
                                       "new-file.txt"], cwd=self.project, capture_output=True, text=True)
            self.assertEqual(0, repeated.returncode, repeated.stderr)
        self.assertEqual("user work\n", (Path(event["baseline_dir"]) / old.name).read_text())
        marker = workflow.state.baseline_marker_directory(event["baseline_dir"]) / (workflow.state.digest("new-file.txt") + ".json")
        self.assertEqual({"kind": "missing"}, json.loads(marker.read_text())["state"])
        old.write_text("user work\n")
        checked = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task), "scope-check"],
                                 cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, checked.returncode, checked.stderr)
        self.assertIn("existing-user-work.txt", workflow.scope_input(event["scope_path"], self.c))

    def test_non_git_cannot_hide_adoption_before_handoff(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(erase=True)

    def test_non_git_adoption_survives_an_author_retry(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True)

    def test_non_git_retry_reconciles_unregistered_partial_work(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, retry_unowned=True)

    def test_non_git_retry_reconciles_completed_handoff_with_unregistered_work(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, completed_unowned=True)

    def test_observed_author_handoff_continues_scope_reconciliation_with_original_budget(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(
            retry=True, completed_unowned=True, observed=True)

    def test_observed_author_handoff_respects_exhausted_scope_budget(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(
            retry=True, completed_unowned=True, observed=True, exhausted=True)

    def test_non_git_scope_reconciliation_budget_is_enforced(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, completed_unowned=True, exhausted=True)

    def test_non_git_mixed_scope_and_technical_retries_are_charged_separately(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, completed_unowned=True, mixed=True)

    def test_non_git_reported_blocker_is_not_retried_as_scope_reconciliation(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(blocked_unowned=True)

    def test_non_git_retry_preserves_an_unfamiliar_concurrent_change(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, retry_unowned=True, unknown=True)

    def test_non_git_scope_budget_does_not_reset_after_first_reconciliation(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, completed_unowned=True, scope_twice=True)

    def test_later_author_attempt_rejects_changed_prior_reconciliation(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(
            retry=True, completed_unowned=True, scope_twice=True, tamper_history=True)

    def test_non_git_reconciliation_refuses_source_drift_before_retry(self):
        self.test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(retry=True, retry_unowned=True, drift=True)

    def test_non_git_author_can_adopt_an_unprepared_edit_before_handoff(self, erase=False, retry=False, retry_unowned=False, drift=False, completed_unowned=False, exhausted=False, mixed=False, blocked_unowned=False, unknown=False, scope_twice=False, observed=False, tamper_history=False):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        if completed_unowned:
            self.c["autonomy"]["scope_reconciliation_retries"] = 0 if exhausted else 1 if scope_twice else 2
            self.c["autonomy"]["technical_retries"] = 1 if mixed else 0
        self.save("contract.json", self.c)
        if observed:
            started = datetime.now(timezone.utc) - timedelta(minutes=1)
            run_path = self.save("run.json", {"schema_version": 2, "run_id": self.run.name, "workflow": "fix",
                "repos": ["api"], "started_at": started.isoformat(), "description": "Fix the original scenario"})
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.base, self.scope = Path(event["baseline_dir"]), event["scope_path"]
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)
        if observed:
            self.save("operations/scheduler-start.json", {"schema_version": 1, "run_id": self.run.name,
                "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                "run_sha256": workflow.sha(run_path), "started_at": started.isoformat(),
                "deadline_at": (started + timedelta(days=1)).isoformat()})
            binding = workflow.state.controller_binding.scope(self.contract, (), workflow.sha(self.contract))
            binding.__enter__()
            self.addCleanup(binding.__exit__, None, None, None)
        (self.project / ".codex/agents").mkdir(parents=True)
        (self.project / ".codex/agents/implementer.toml").write_text(
            'name = "implementer"\ndeveloper_instructions = "Implement"\n')
        executable = self.project / "codex"
        if scope_twice:
            marker = self.project / "first-attempt"
            injection = ('first_attempt = not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         'if first_attempt:\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'else:\n'
                         ' call("adopt-edit", "new-file.txt")\n'
                         ' (pathlib.Path(task["repo_path"]) / "another.txt").write_text("other content\\n")\n')
        elif blocked_unowned:
            injection = ('(pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'answer=json.dumps({"status":"blocked","reason":"Missing required credential"})\n'
                         'for event in [{"type":"thread.started","thread_id":"first-writer"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                         'sys.exit(0)\n')
        elif mixed:
            marker = self.project / "attempt-count"
            injection = ('marker = pathlib.Path(' + repr(str(marker)) + ')\n'
                         'attempt = int(marker.read_text()) if marker.exists() else 0\n'
                         'marker.write_text(str(attempt + 1))\n'
                         'first_attempt = attempt == 0\n'
                         'if first_attempt:\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'elif attempt == 1:\n'
                         ' call("adopt-edit", "new-file.txt")\n'
                         ' for event in [{"type":"thread.started","thread_id":"retry-writer"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                         ' sys.exit(0)\n')
        elif completed_unowned:
            marker = self.project / "first-attempt"
            injection = ('first_attempt = not pathlib.Path(' + repr(str(marker)) + ').exists()\n'
                         'if first_attempt:\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'else:\n call("adopt-edit", "new-file.txt")\n')
        elif retry:
            marker = self.project / "first-attempt"
            injection = ('if not pathlib.Path(' + repr(str(marker)) + ').exists():\n'
                         ' pathlib.Path(' + repr(str(marker)) + ').touch()\n'
                         ' (pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         + ('' if retry_unowned else ' call("adopt-edit", "new-file.txt")\n') +
                         ' for event in [{"type":"thread.started","thread_id":"first-writer"},'
                         '{"type":"item.completed","item":{"type":"agent_message","text":"not json"}},'
                         '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                         ' sys.exit(0)\n')
            if retry_unowned:
                if unknown:
                    injection += ('answer=json.dumps({"status":"blocked","reason":"Unfamiliar concurrent change"})\n'
                                  'for event in [{"type":"thread.started","thread_id":"reviewing-writer"},'
                                  '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
                                  '{"type":"turn.completed","usage":{}}]: print(json.dumps(event))\n'
                                  'sys.exit(0)\n')
                else:
                    injection += 'call("adopt-edit", "new-file.txt")\n'
        else:
            injection = ('(pathlib.Path(task["repo_path"]) / "new-file.txt").write_text("new content\\n")\n'
                         'call("adopt-edit", "new-file.txt")\n')
        if erase:
            injection += 'next((evidence / "adoptions").glob("*.json")).unlink()\n'
        script = author_script().replace('call("begin-edit", "source.txt")\n',
                                         injection + 'call("begin-edit", "source.txt")\n', 1)
        if completed_unowned:
            script = script.replace('call("scope-check")\n',
                                    'if False: call("scope-check")\n' if scope_twice else 'if not first_attempt: call("scope-check")\n')
        executable.write_text(script)
        executable.chmod(0o755)
        args = (self.project, self.contract, "api", "codex", str(executable))
        if drift:
            real_start = setup.implementation.phase.start
            def interrupted(*args, **kwargs):
                if "-retry-1" in args[2]:
                    raise OSError("interrupted before retry")
                return real_start(*args, **kwargs)
            with patch.object(setup.implementation.phase, "start", side_effect=interrupted):
                with self.assertRaisesRegex(OSError, "interrupted before retry"):
                    result = setup.implementation.advance(*args, verify_models=False)
                    deadline = time.monotonic() + 120
                    while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
                        time.sleep(.02)
                        result = setup.implementation.advance(*args, verify_models=False)
            outside = self.repo / "new-file.txt"
            outside.write_text("concurrent user work\n")
            stopped = setup.implementation.advance(*args, verify_models=False)
            self.assertEqual("blocked", stopped["status"], stopped)
            self.assertIn("reconciliation changed", stopped["reason"])
            self.assertEqual("concurrent user work\n", outside.read_text())
            return
        result = setup.implementation.advance(*args, verify_models=False)
        deadline = time.monotonic() + 120
        if observed:
            identifier = result["phase_id"]
            while time.monotonic() < deadline:
                result = setup.implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
                if result["status"] in {"retry-ready", "blocked"}:
                    break
                time.sleep(.02)
            self.assertEqual("blocked" if exhausted else "retry-ready", result["status"], result)
            self.assertEqual("scope-reconciliation", result["failure"], result)
            self.assertFalse(list((self.run / "api/author").glob("*/retry-decision.json")))
            task_path = self.run / "tasks" / (identifier + ".json")
            before = {str(path.relative_to(self.run)): path.read_bytes() for path in self.run.rglob("*") if path.is_file()}
            report = setup.implementation.observe_scope_reconciliation(self.project, task_path)
            after = {str(path.relative_to(self.run)): path.read_bytes() for path in self.run.rglob("*") if path.is_file()}
            self.assertEqual(["new-file.txt"], report["unowned_paths"])
            self.assertEqual(before, after)
            lock_path = self.run / "operations" / "failed-check-boundary.lock"
            saved_lock = lock_path.with_suffix(".saved")
            lock_path.rename(saved_lock)
            try:
                with self.assertRaises((OSError, ValueError)):
                    setup.implementation.observe_scope_reconciliation(self.project, task_path)
                self.assertFalse(lock_path.exists())
            finally:
                saved_lock.rename(lock_path)
            with patch.object(setup.implementation, "observe_scope_reconciliation", side_effect=ValueError("invalid scope")):
                rejected = setup.implementation.advance(*args, verify_models=False, observe_phase_id=identifier)
                rejected_normal = setup.implementation.advance(*args, verify_models=False, enforce_deadline=True)
            self.assertEqual("blocked", rejected["status"], rejected)
            self.assertNotEqual("scope-reconciliation", rejected.get("failure"), rejected)
            self.assertIn("invalid scope", rejected["reason"])
            self.assertEqual("blocked", rejected_normal["status"], rejected_normal)
            self.assertNotEqual("scope-reconciliation", rejected_normal.get("failure"), rejected_normal)
            self.assertIn("invalid scope", rejected_normal["reason"])
            for attempt in (rejected, rejected_normal):
                self.assertEqual((0, 0 if exhausted else 2),
                                 (attempt["scope_reconciliation_retries_used"],
                                  attempt["scope_reconciliation_retries_limit"]))
            if not exhausted:
                result = setup.implementation.advance(*args, verify_models=False, enforce_deadline=True)
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.02)
            result = setup.implementation.advance(*args, verify_models=False, enforce_deadline=observed)
        if blocked_unowned or unknown:
            self.assertEqual("blocked", result["status"], result)
            self.assertIn("Unfamiliar concurrent change" if unknown else "Missing required credential", result["reason"])
            self.assertEqual("new content\n", (self.repo / "new-file.txt").read_text())
            self.assertEqual(2 if unknown else 1, len(list((self.run / "operations").glob("auto-implement-*-task.json"))))
            return
        if exhausted or scope_twice:
            self.assertEqual("blocked", result["status"], result)
            self.assertEqual("Implementation scope reconciliation retries exhausted", result["reason"])
            self.assertEqual("new content\n", (self.repo / "new-file.txt").read_text())
            self.assertEqual(0, result["technical_retries_used"])
            if scope_twice:
                self.assertEqual(1, result["scope_reconciliation_retries_used"])
                self.assertEqual("other content\n", (self.repo / "another.txt").read_text())
            if tamper_history:
                decision = next((self.run / "api/author").glob("*/retry-decision.json"))
                original = decision.read_bytes()
                events = workflow.history(self.run / "api")
                value = setup.implementation.workflow.contract(self.contract)
                selected = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                    events[-1][1], events[-1][2], observe_phase_id=result["phase_id"], require_existing=True)
                self.assertEqual(result["phase_id"], selected[0], selected)
                self.assertIsNone(selected[2], selected)
                altered = json.loads(original)
                altered["reconciliation"]["unowned_paths"] = ["other.txt"]
                try:
                    decision.write_text(json.dumps(altered))
                    rejected = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                        events[-1][1], events[-1][2], observe_phase_id=result["phase_id"], require_existing=True)
                    self.assertEqual("blocked", rejected[2]["status"], rejected)
                    self.assertIn("reconciliation", rejected[2]["reason"])
                    decision.write_bytes(original + b" ")
                    rejected = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                        events[-1][1], events[-1][2], observe_phase_id=result["phase_id"], require_existing=True)
                    self.assertEqual("blocked", rejected[2]["status"], rejected)
                    self.assertIn("does not bind its retry decision", rejected[2]["reason"])
                finally:
                    decision.write_bytes(original)
            return
        if erase:
            self.assertNotEqual("implemented", result["status"], result)
            return
        self.assertEqual("implemented", result["status"], result)
        if retry:
            self.assertEqual(1 if mixed or not completed_unowned else 0, result["technical_retries_used"])
        if completed_unowned:
            self.assertEqual(1, result["scope_reconciliation_retries_used"])
        self.assertEqual("new content\n", (self.repo / "new-file.txt").read_text())
        event = workflow.history(self.run / "api")[-1][2]
        self.assertIn("new-file.txt", event["scope"])
        adoption = next((self.run / "api/author").glob("*/evidence/adoptions/*.json"), None)
        if adoption is None:
            adoption = next(self.run.glob("**/adoptions/*.json"))
        self.assertEqual(workflow.sha(adoption), event["artifact_hashes"][str(adoption)])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        if mixed:
            decisions = list((self.run / "api/author").glob("*/retry-decision.json"))
            technical = next(path for path in decisions if "reconciliation" not in json.loads(path.read_text()))
            original_technical = technical.read_bytes()
            ready = next(event for event in workflow.history(self.run / "api") if event[2]["status"] == "ready")
            value = setup.implementation.workflow.contract(self.contract)
            try:
                technical.write_bytes(original_technical + b" ")
                rejected = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                    ready[1], ready[2], observe_phase_id=result["phase_id"], require_existing=True)
                self.assertEqual("blocked", rejected[2]["status"], rejected)
                self.assertIn("does not bind its retry decision", rejected[2]["reason"])
                technical.unlink()
                missing = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                    ready[1], ready[2])
                self.assertEqual("blocked", missing[2]["status"], missing)
                self.assertIn("prior retry decision is missing", missing[2]["reason"])
                self.assertFalse(technical.exists())
                technical.write_bytes(original_technical)
                verify_retry = setup.implementation.validate_recorded_retry
                def remove_after_validation(*args):
                    result = verify_retry(*args)
                    if args[6] == technical:
                        technical.unlink()
                    return result
                with patch.object(setup.implementation, "validate_recorded_retry", side_effect=remove_after_validation):
                    missing = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                        ready[1], ready[2])
                self.assertEqual("blocked", missing[2]["status"], missing)
                self.assertIn("prior retry decision disappeared", missing[2]["reason"])
                self.assertFalse(technical.exists())
                technical.write_bytes(original_technical)
                next_task = self.run / "operations" / (result["phase_id"] + "-task.json")
                original_task = next_task.read_bytes()
                try:
                    next_task.unlink()
                    technical.unlink()
                    missing = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                        ready[1], ready[2])
                    self.assertEqual("blocked", missing[2]["status"], missing)
                    self.assertIn("prior retry decision is missing", missing[2]["reason"])
                    self.assertFalse(technical.exists())
                    technical.write_bytes(original_technical)
                    def remove_during_scope_check(*args):
                        technical.unlink()
                        return "{}"
                    with patch.object(setup.implementation, "artifact_helper", side_effect=remove_during_scope_check):
                        missing = setup.implementation.select_attempt(self.project, Path(self.contract), value, "api",
                            ready[1], ready[2])
                    self.assertEqual("blocked", missing[2]["status"], missing)
                    self.assertFalse(technical.exists())
                finally:
                    next_task.write_bytes(original_task)
            finally:
                technical.write_bytes(original_technical)
        if retry_unowned or completed_unowned:
            decisions = list((self.run / "api/author").glob("*/retry-decision.json"))
            decision = next(path for path in decisions if "reconciliation" in json.loads(path.read_text()))
            body = json.loads(decision.read_text())
            self.assertEqual(["new-file.txt"], body["reconciliation"]["unowned_paths"])
            if completed_unowned:
                self.assertEqual("scope-reconciliation", body["failure"])
            original = decision.read_bytes()
            decision.write_bytes(original + b" ")
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
            decision.write_bytes(original)
        adoption.write_bytes(adoption.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")

    def test_non_git_first_touch_rejects_rewritten_outside_baseline_and_marker(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        outside = self.repo / "existing-user-work.txt"
        outside.write_text("user work\n")
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        baseline = Path(event["baseline_dir"])
        backup = baseline / "existing-user-work.txt"
        backup.write_text("forged baseline\n")
        marker = workflow.state.baseline_marker_directory(baseline) / (workflow.state.digest("existing-user-work.txt") + ".json")
        record = json.loads(marker.read_text())
        record["state"] = workflow.state.file_state(backup)
        marker.write_text(json.dumps(record))
        task = self.run / "task.json"
        helper = str(self.project / ".agents/workflows/ship-fix/scripts/ship_artifacts.py")
        prepared = subprocess.run([sys.executable, "-I", "-B", helper, "init-task", "--contract", self.contract,
                   "--repo", "api", "--touched", event["scope_path"], "--baseline", event["baseline_dir"],
                   "--evidence-dir", str(self.run / "evidence"), "--out", str(task), "--scope-file", event["scope_path"],
                   "--source-scope", event["source_scope_path"]], cwd=self.project, capture_output=True, text=True)
        self.assertEqual(0, prepared.returncode, prepared.stderr)
        for command in ("begin-edit", "adopt-edit"):
            touched = subprocess.run([sys.executable, "-I", "-B", helper, "--task", str(task),
                                      command, "existing-user-work.txt"], cwd=self.project,
                                     capture_output=True, text=True)
            self.assertNotEqual(0, touched.returncode)
            self.assertIn("complete initial inventory", touched.stderr)
        self.assertEqual("user work\n", outside.read_text())

    def test_non_git_initialization_retries_a_stale_unpublished_candidate(self):
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        self.descriptor()
        original = setup.review.helper
        def interrupted(project, *args, **kwargs):
            if args[0] == "transition":
                raise OSError("interrupted before transition")
            return original(project, *args, **kwargs)
        with patch.object(setup.review, "helper", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before transition"):
                self.advance()
        old = list((self.run / "inventory-candidates").glob("*/inventory.json"))
        self.assertEqual(1, len(old))
        self.source.write_text("new user work\n")
        result = self.advance()
        self.assertEqual("initialized", result["status"])
        event = workflow.history(self.run / "api")[-1][2]
        self.assertNotEqual(str(old[0]), event["non_git_inventory_path"])
        self.assertEqual("new user work\n", (Path(event["baseline_dir"]) / "source.txt").read_text())
        self.assertEqual(2, len(list((self.run / "inventory-candidates").glob("*/inventory.json"))))

    def test_missing_descriptor_does_not_initialize_or_validate_setup(self):
        result = self.advance()
        self.assertEqual("blocked", result["status"])
        self.assertFalse(workflow.history(self.run / "api"))
        self.assertFalse((self.run / "telemetry").exists())

    def test_interrupted_initialization_reuses_setup_and_source(self):
        self.descriptor()
        original = setup.review.helper
        def interrupt_transition(project, *args, **kwargs):
            if args[0] == "transition":
                raise OSError("interrupted before transition")
            return original(project, *args, **kwargs)
        with patch.object(setup.review, "helper", side_effect=interrupt_transition):
            with self.assertRaisesRegex(OSError, "interrupted before transition"):
                self.advance()
        source = self.run / "api/auto-initial-source.json"
        before = source.read_bytes()
        self.assertEqual("initialized", self.advance()["status"])
        self.assertEqual(before, source.read_bytes())
        self.assertEqual(1, len(list((self.run / "telemetry").glob("setup-auto-*-end.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_interrupted_setup_attempt_is_not_rewritten(self):
        self.descriptor()
        telemetry = self.run / "telemetry"
        telemetry.mkdir(exist_ok=True)
        start = telemetry / "setup-auto-interrupted-start.json"
        start.write_text(json.dumps({"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "repo": None,
                                     "phase_id": "setup-auto-interrupted", "event": "phase-start", "phase": "setup",
                                     "at": "2026-01-01T00:00:00+00:00", "session_id": ""}))
        before = start.read_bytes()
        self.assertEqual("initialized", self.advance()["status"])
        self.assertEqual(before, start.read_bytes())
        self.assertFalse(start.with_name("setup-auto-interrupted-end.json").exists())
        self.assertEqual(1, len(list(telemetry.glob("setup-auto-*-end.json"))))
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])

    def test_changed_source_after_interruption_is_not_rebased(self):
        self.descriptor()
        original = setup.review.helper
        def interrupt_transition(project, *args, **kwargs):
            if args[0] == "transition":
                raise OSError("interrupted")
            return original(project, *args, **kwargs)
        with patch.object(setup.review, "helper", side_effect=interrupt_transition):
            with self.assertRaises(OSError):
                self.advance()
        self.source.write_text("unrelated change\n")
        with self.assertRaises(ValueError):
            self.advance()
        self.assertFalse(workflow.history(self.run / "api"))

    def test_invalid_or_wrong_contract_scope_is_rejected(self):
        self.descriptor(source_scope=["../outside"])
        with self.assertRaises(ValueError):
            self.advance()
        self.descriptor(contract_sha256="0" * 64)
        with self.assertRaisesRegex(ValueError, "does not bind"):
            self.advance()

    def test_scope_cannot_expand_between_initialization_and_preflight(self):
        self.descriptor()
        self.assertEqual("initialized", self.advance()["status"])
        event = workflow.history(self.run / "api")[-1][2]
        Path(event["scope_path"]).write_text(json.dumps(["source.txt", "unexpected.txt"]))
        gates = setup.load("autonomous_gates")
        with self.assertRaisesRegex(ValueError, "scope changed"):
            gates.advance(self.project, self.contract, "api", kind="preflight")

    def test_scope_cannot_read_excluded_source(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("private")
        self.c["read_excludes"] = {"api": ["private"]}
        self.save("contract.json", self.c)
        self.descriptor(source_scope=["private/secret.txt"])
        with self.assertRaises(ValueError):
            self.advance()
        self.assertFalse(workflow.history(self.run / "api"))
