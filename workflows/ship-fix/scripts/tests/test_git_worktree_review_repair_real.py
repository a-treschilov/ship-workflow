"""Git worktree protection must allow recorded review repair and technical retries."""

import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from autonomous_schedule_fixtures import AutonomousScheduleFixture
from lifecycle_context import workflow

LIB = Path(__file__).resolve().parents[2] / "lib"


def load(name):
    spec = importlib.util.spec_from_file_location("ship_test_git_repair_" + name, LIB / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GitWorktreeReviewRepairTests(AutonomousScheduleFixture, unittest.TestCase):
    review_repair_timeout = 600

    def setUp(self):
        super().setUp()
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        git("add", "--", "source.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def ready(self):
        (self.run / "operations").mkdir(exist_ok=True)
        self.c["telemetry_policy"]["non_git_inventory_required"] = True
        self.save("contract.json", self.c)
        value = workflow.contract(self.contract)
        inventory = load("git_worktree_inventory")
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        saved = inventory.prepare_or_reuse(self.repo, self.run, value, "api", workflow=workflow, journal=journal)
        descriptor = self.run / "inputs" / ("autonomy-scope-" + workflow.state.digest("api") + ".json")
        descriptor.parent.mkdir(parents=True, exist_ok=True)
        descriptor.write_text(json.dumps({"schema_version": 1, "run_id": value["run_id"], "repo": "api",
            "contract_sha256": workflow.guarded_sha(self.contract, value), "scope": ["source.txt"],
            "source_scope": ["source.txt"], "excludes": []}))
        source_scope = self.save("source-scope.json", ["source.txt"])
        source = self.capture("initial-git-source.json")
        request = self.save("initial-git-request.json", {"status": "initialized", "source_manifest": source,
            "scope_path": self.scope, "source_scope_path": source_scope, "baseline_dir": saved["baseline_dir"],
            "excludes": [], "autonomy_scope_descriptor_path": str(descriptor),
            "autonomy_scope_descriptor_sha256": workflow.guarded_sha(descriptor, value),
            "git_worktree_inventory_path": saved["inventory_path"], "git_worktree_inventory_sha256": saved["inventory_sha256"]})
        workflow.transition(self.contract, "api", request, str(self.run / "api/state-1.json"))
        self.base = Path(saved["baseline_dir"])
        if getattr(self, "protected_repair", False) or getattr(self, "protected_repair_safe", False):
            (self.repo / "generated.log").write_text("protected user content\n")
        proof = self.evidence("env.runtime", "static")
        preflight = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=preflight)

    def test_partial_review_repair_retries_from_recorded_git_source(self):
        self.exercise_controller_review_repair(partial=True)

    def test_unregistered_repair_edit_does_not_destroy_protected_content(self):
        self.protected_repair = True
        (self.repo / ".gitignore").write_text("generated.log\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "ignore fixture"],
                       check=True, capture_output=True)
        self.exercise_controller_review_repair(partial=False)

    def test_registered_repair_keeps_protected_content_across_retry(self):
        self.protected_repair_safe = True
        (self.repo / ".gitignore").write_text("generated.log\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", ".gitignore"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture", "-c",
                        "user.email=fixture@example.invalid", "commit", "-qm", "ignore fixture"],
                       check=True, capture_output=True)
        self.exercise_controller_review_repair(partial=True)
        starts = [json.loads(path.read_text()) for path in (self.run / "telemetry").glob("auto-repair-*-start.json")]
        records = [item["writer_git_source"] for item in starts if item.get("writer_git_source", {}).get("protection")]
        self.assertTrue(records)
        saved = json.loads(Path(records[0]["protection"]["path"]).read_text())
        backup = Path(saved["baseline_dir"]) / "generated.log"
        self.assertEqual("protected user content\n", backup.read_text())
        backup.write_text("tampered\n")
        with self.assertRaises(ValueError):
            workflow.validate_history(self.contract, "api")


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(GitWorktreeReviewRepairTests(name) for name in
        ("test_partial_review_repair_retries_from_recorded_git_source",
         "test_unregistered_repair_edit_does_not_destroy_protected_content",
         "test_registered_repair_keeps_protected_content_across_retry"))
