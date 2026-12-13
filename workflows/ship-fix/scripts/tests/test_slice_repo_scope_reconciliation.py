"""Unregistered work may be attributed only to a unique approved slice."""

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lifecycle_context import workflow

path = Path(__file__).resolve().parents[2] / "lib/slice_repo_scope_reconciliation.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_scope_reconciliation", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class SliceRepoScopeReconciliationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("SHIP_TEST_TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.root = str(Path(temporary.name).resolve())
        self.names = workflow.state.PathNames(self.root)
        self.schedule = {"slices": [{"id": "a", "write_scope": ["src/a/**"]},
                                    {"id": "b", "write_scope": ["src/b/**"]}]}

    def select(self, paths, owners=None):
        return module.candidates(paths, "a", self.schedule, owners or {}, self.names, workflow=workflow)

    def test_selects_unique_scope_without_sibling_owner(self):
        self.assertEqual(["src/a/new.py"], self.select(["src/a/new.py"]))
        self.assertEqual(["src/a/new.py"], self.select(["src/a/new.py"], {"src/a/new.py": ["a"]}))

    def test_prompt_marker_binds_the_exact_paths(self):
        self.assertEqual('SLICE_INTEGRATION_RECONCILE=["a","b"]', module.prompt_marker(["b", "a"]))
        self.assertNotEqual(module.prompt_marker(["a"]), module.prompt_marker(["a", "b"]))

    def test_refuses_shared_scope_and_foreign_recorded_ownership(self):
        with self.assertRaises(ValueError):
            self.select(["src/a/new.py"], {"src/a/new.py": ["b"]})
        self.schedule["slices"][1]["write_scope"].append("src/a/**")
        with self.assertRaises(ValueError):
            self.select(["src/a/new.py"])

    def manifest(self, files):
        data = {"repo_path": self.root, "head": None, "files": files}
        return {**data, "fingerprint": workflow.state.digest(data)}

    def test_binds_unregistered_work_to_the_observed_attempt(self):
        before = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "old"}})
        after = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "new"},
                               "src/a/new.py": {"kind": "file", "sha256": "created"}})
        result = module.reconcile(before, after, ["src/a/new.py"], ["src/a/old.py"], "a",
                                  self.schedule, {}, self.names, workflow=workflow)
        self.assertEqual(["src/a/new.py"], result)
        for reported in (["src/a/old.py"], ["src/a/new.py", "src/a/unrelated.py"], []):
            with self.subTest(reported=reported), self.assertRaises(ValueError):
                module.reconcile(before, after, reported, ["src/a/old.py"], "a",
                                 self.schedule, {}, self.names, workflow=workflow)
        tampered = {**after, "fingerprint": "tampered"}
        with self.assertRaises(ValueError):
            module.reconcile(before, tampered, ["src/a/new.py"], ["src/a/old.py"], "a",
                             self.schedule, {}, self.names, workflow=workflow)
        with self.assertRaisesRegex(ValueError, "deletion"):
            module.reconcile(after, before, ["src/a/new.py"], ["src/a/old.py"], "a",
                             self.schedule, {}, self.names, workflow=workflow)

    def test_report_must_bind_the_original_inventory_and_observed_changes(self):
        before = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "old"}})
        after = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "old"},
                               "src/a/new.py": {"kind": "file", "sha256": "new"}})
        inventory = {"path": "/run/inventory.json", "sha256": "sealed"}
        report = {"schema_version": 1, "unowned_paths": ["src/a/new.py"], "source": after,
                  "inventory": inventory}
        self.assertEqual(["src/a/new.py"], module.validate_report(
            report, inventory, before, ["src/a/old.py"], "a", self.schedule, {}, self.names, workflow=workflow))
        for altered in ({**report, "inventory": {"path": inventory["path"], "sha256": "other"}},
                        {**report, "unowned_paths": ["src/a/unrelated.py"]}, {**report, "extra": True}):
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                module.validate_report(altered, inventory, before, ["src/a/old.py"], "a", self.schedule, {},
                                       self.names, workflow=workflow)

    def test_deletion_requires_the_unchanged_original_inventory(self):
        original = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "original"}})
        deleted = self.manifest({})
        self.assertEqual(["src/a/old.py"], module.reconcile(original, deleted, ["src/a/old.py"], [], "a",
            self.schedule, {}, self.names, workflow=workflow, initial=original))
        changed = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "changed"}})
        with self.assertRaisesRegex(ValueError, "unchanged preserved"):
            module.reconcile(changed, deleted, ["src/a/old.py"], [], "a", self.schedule, {}, self.names,
                             workflow=workflow, initial=original)
        link = self.manifest({"src/a/old.py": {"kind": "symlink", "target": "elsewhere"}})
        with self.assertRaisesRegex(ValueError, "unchanged preserved"):
            module.reconcile(link, deleted, ["src/a/old.py"], [], "a", self.schedule, {}, self.names,
                             workflow=workflow, initial=link)
        module.match_expected(deleted, {"src/a/old.py": workflow.state.MISSING}, self.names, workflow=workflow)
        with self.assertRaisesRegex(ValueError, "changed between"):
            module.match_expected(changed, {"src/a/old.py": workflow.state.MISSING}, self.names, workflow=workflow)

    def test_baseline_is_bound_to_attempt_and_contract(self):
        value = {"run_id": "run", "repo_paths": {"repo": self.root},
                 "telemetry_policy": {"non_git_inventory_required": True}}
        source = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "old"}})
        record = module.observation(value, "repo", "a", "phase-1", "contract", "checkpoint", source,
                                    workflow=workflow)
        self.assertEqual(source, module.verify_observation(record, value, "repo", "a", "phase-1",
                                                           "contract", "checkpoint", workflow=workflow))
        for changed in ({**record, "phase_id": "other"}, {**record, "contract_sha256": "other"},
                        {**record, "source": {**source, "fingerprint": "other"}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                module.verify_observation(changed, value, "repo", "a", "phase-1", "contract", "checkpoint",
                                          workflow=workflow)

    def test_full_baseline_must_match_scoped_phase_observation(self):
        old = {"kind": "file", "sha256": "old"}
        full = self.manifest({"src/a/old.py": old, "src/a/other.py": old})
        scoped = self.manifest({"src/a/old.py": old})
        module.match_scoped(full, scoped, self.names, workflow=workflow)
        changed = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "changed"}})
        with self.assertRaises(ValueError):
            module.match_scoped(full, changed, self.names, workflow=workflow)

    def test_reconciled_file_cannot_change_between_attempts(self):
        original = {"kind": "file", "sha256": "before"}
        source = self.manifest({"src/a/new.py": original})
        module.match_expected(source, {"src/a/new.py": original}, self.names, workflow=workflow)
        changed = self.manifest({"src/a/new.py": {"kind": "file", "sha256": "user-change"}})
        with self.assertRaisesRegex(ValueError, "between integration attempts"):
            module.match_expected(changed, {"src/a/new.py": original}, self.names, workflow=workflow)

    def test_phase_report_rederives_original_ownership(self):
        root = Path("/run")
        value = {"run_id": "run", "repo_paths": {"repo": self.root},
                 "telemetry_policy": {"non_git_inventory_required": True},
                 "slice_schedules": {"repo": {"path": "/run/schedule.json"}}}
        before = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "old"}})
        after = self.manifest({"src/a/old.py": {"kind": "file", "sha256": "old"},
                               "src/a/new.py": {"kind": "file", "sha256": "new"}})
        inventory = {"path": "/run/inventory.json", "sha256": "inventory-sha"}
        auth = {"starting_slices": {
            "a": {"state_path": "/run/a.json", "state_sha256": "a-sha", "author_agent_id": "author-a"},
            "b": {"state_path": "/run/b.json", "state_sha256": "b-sha", "author_agent_id": "author-b"}}}
        checkpoint = {"slice_id": "a", "author_agent_id": "author-a", "previous_state_sha256": "a-sha",
                      "contract_sha256": "contract-sha", "authorization_path": "/run/auth.json",
                      "authorization_sha256": "auth-sha"}
        start = {"event": "phase-start", "run_id": "run", "repo": "repo", "slice_id": "a", "phase_id": "phase",
                 "phase": "review-fix", "action": "integration-fix", "agent_id": "author-a",
                 "integration_checkpoint_path": "/run/checkpoint.json", "integration_checkpoint_sha256": "checkpoint-sha",
                 "slice_integration_source": {"authorization_path": "/run/auth.json", "authorization_sha256": "auth-sha"},
                 "repair_source": {"manifest": before}}
        start["slice_integration_inventory"] = module.observation(
            value, "repo", "a", "phase", "contract-sha", "checkpoint-sha", before, workflow=workflow,
            registered=["src/a/old.py"])
        task = {"contract": "/run/contract.json", "repo": "repo", "slice_id": "a", "slice_author_phase_id": "phase",
                "integration_checkpoint_path": "/run/checkpoint.json", "integration_checkpoint_sha256": "checkpoint-sha",
                "touched": "/run/touched.json"}
        initial = {"non_git_inventory_path": inventory["path"], "non_git_inventory_sha256": inventory["sha256"],
                   "artifact_hashes": {inventory["path"]: inventory["sha256"]}}
        files = {"/run/telemetry/phase-start.json": start, "/run/tasks/phase.json": task,
                 "/run/checkpoint.json": checkpoint,
                 "/run/auth.json": auth,
                 inventory["path"]: {"run_id": "run", "repo": "repo", "contract_sha256": "contract-sha", "source": before},
                 "/run/a.json": {"status": "accepted", "author_agent_id": "author-a", "touched": ["src/a/old.py"]},
                 "/run/b.json": {"status": "accepted", "author_agent_id": "author-b", "touched": ["src/b/old.py"]}}
        hashes = {"/run/contract.json": "contract-sha", "/run/checkpoint.json": "checkpoint-sha",
                  inventory["path"]: inventory["sha256"], "/run/a.json": "a-sha", "/run/b.json": "b-sha",
                  "/run/auth.json": "auth-sha",
                  "/run/telemetry/phase-start.json": "start-sha", "/run/tasks/phase.json": "task-sha"}
        class Facade:
            def __getattr__(self, name):
                return getattr(workflow, name)
            def guarded_load(self, path, value):
                return files[str(path)]
            def guarded_sha(self, path, value):
                return hashes[str(path)]
            def history(self, path, value):
                return [(None, None, initial)]
            def checked_slice_schedule(self, *args):
                return self_schedule, {}
            def scope_input(self, *args):
                return ["src/a/old.py"]
            def source_names(self, *args):
                return self_names
        self_schedule, self_names = self.schedule, self.names
        report = {"schema_version": 1, "unowned_paths": ["src/a/new.py"], "source": after, "inventory": inventory}
        with patch.object(module.authorization, "verify_historical", return_value=auth):
            result = module.verify_phase_report(root / "contract.json", value, "repo", "a", "phase",
                root / "telemetry/phase-start.json", root / "tasks/phase.json", auth, report, workflow=Facade())
            self.assertEqual(["src/a/new.py"], result["paths"])
            files["/run/b.json"]["touched"] = ["src/a/new.py"]
            with self.assertRaises(ValueError):
                module.verify_phase_report(root / "contract.json", value, "repo", "a", "phase",
                    root / "telemetry/phase-start.json", root / "tasks/phase.json", auth, report, workflow=Facade())

    def test_refuses_escape_duplicates_and_outside_scope(self):
        for paths in (["../secret"], ["src/b/file.py"], ["src/a/a.py", "src/a/a.py"], []):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.select(paths)
