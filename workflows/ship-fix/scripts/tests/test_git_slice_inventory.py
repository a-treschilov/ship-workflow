"""Git reconciliation must not infer ownership of pre-existing user work."""

import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from lifecycle_context import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_slice_inventory.py"
spec = importlib.util.spec_from_file_location("ship_test_git_slice_inventory", path)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


class GitSliceInventoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("SHIP_TEST_TMPDIR"))
        self.addCleanup(temporary.cleanup)
        self.root = str(Path(temporary.name).resolve())
        self.names = workflow.state.PathNames(self.root)
        self.facade = SimpleNamespace(state=workflow.state, require=workflow.require, in_scope=workflow.in_scope,
                                      guard_path=lambda *args: None)
        self.schedule = {"slices": [{"id": "a", "write_scope": ["src/a/**"]},
                                    {"id": "b", "write_scope": ["src/b/**"]}]}
        self.old = {"kind": "file", "sha256": "before"}
        self.new = {"kind": "file", "sha256": "after"}

    def source(self, files, head="head"):
        data = {"repo_path": self.root, "head": head, "files": files}
        return {**data, "fingerprint": workflow.state.digest(data)}

    def select(self, initial, before, after, *, names=None):
        return inventory.reconciled_paths(initial, before, after, ["src/a/new.py"], ["src/a/old.py"], "a",
                                   self.schedule, {}, names or self.names, workflow=self.facade, value={})

    def test_only_new_file_can_be_reconciled(self):
        initial = self.source({"src/a/old.py": self.old})
        after = self.source({"src/a/old.py": self.old, "src/a/new.py": self.new})
        self.assertEqual(["src/a/new.py"], self.select(initial, initial, after))
        preexisting = self.source({"src/a/old.py": self.old, "src/a/new.py": self.old})
        with self.assertRaises(ValueError):
            self.select(preexisting, preexisting, after)
        self.assertEqual(["src/a/new.py"], inventory.reconciled_paths(preexisting, preexisting, after,
            ["src/a/new.py"], ["src/a/old.py"], "a", self.schedule, {}, self.names, workflow=self.facade,
            value={}, preserved=["src/a/new.py"]))
        changed_before = self.source({"src/a/old.py": self.old, "src/a/new.py": {"kind": "file", "sha256": "user-wip"}})
        with self.assertRaises(ValueError):
            inventory.reconciled_paths(preexisting, changed_before, after, ["src/a/new.py"], ["src/a/old.py"], "a",
                self.schedule, {}, self.names, workflow=self.facade, value={}, preserved=["src/a/new.py"])
        with self.assertRaises(ValueError):
            self.select(initial, preexisting, after)
        with self.assertRaises(ValueError):
            self.select(initial, initial, self.source(after["files"], head="other"))
        link = self.source({"src/a/old.py": self.old, "src/a/new.py": {"kind": "symlink", "target": "other"}})
        with self.assertRaises(ValueError):
            self.select(initial, initial, link)

    def test_rejects_excluded_or_shared_path(self):
        initial = self.source({"src/a/old.py": self.old})
        after = self.source({"src/a/old.py": self.old, "src/a/new.py": self.new})
        names = workflow.state.PathNames(self.root, ["src/a/new.py"])
        with self.assertRaises(ValueError):
            self.select(initial, initial, after, names=names)
        with self.assertRaisesRegex(ValueError, "source exclusions"):
            inventory.reconciled_paths(initial, initial, after, ["src/a/new.py"], ["src/a/old.py"], "a",
                                self.schedule, {}, self.names, workflow=self.facade, value={}, excludes=["src/a/new.py"])
        self.schedule["slices"][1]["write_scope"].append("src/a/**")
        with self.assertRaises(ValueError):
            self.select(initial, initial, after)

    def test_deletion_requires_preserved_unchanged_initial_file(self):
        original = self.source({"src/a/old.py": self.old, "src/a/new.py": self.old})
        deleted = self.source({"src/a/old.py": self.old})
        args = (original, original, deleted, ["src/a/new.py"], ["src/a/old.py"], "a",
                self.schedule, {}, self.names)
        self.assertEqual(["src/a/new.py"], inventory.reconciled_paths(*args, workflow=self.facade,
            value={}, preserved=["src/a/new.py"]))
        with self.assertRaises(ValueError):
            inventory.reconciled_paths(*args, workflow=self.facade, value={})
        changed = self.source({"src/a/old.py": self.old, "src/a/new.py": self.new})
        with self.assertRaises(ValueError):
            inventory.reconciled_paths(original, changed, deleted, *args[3:], workflow=self.facade,
                value={}, preserved=["src/a/new.py"])
        link = self.source({"src/a/old.py": self.old, "src/a/new.py": {"kind": "symlink", "target": "elsewhere"}})
        with self.assertRaises(ValueError):
            inventory.reconciled_paths(link, link, deleted, *args[3:], workflow=self.facade,
                value={}, preserved=["src/a/new.py"])

    def test_phase_observation_is_bound_to_initialization_and_author_attempt(self):
        value = {"run_id": "run"}
        source = self.source({"src/a/old.py": self.old})
        reference = {"path": "/run/git-scope.json", "sha256": "sealed"}
        self.facade.guarded_sha = lambda *args: "contract-sha"
        record = inventory.observation(value, "repo", "a", "phase", "contract-sha", "checkpoint",
                                       reference, source, ["src/a/old.py"], workflow=self.facade)
        initial = {**reference, "source": source}
        with patch.object(inventory, "genesis", return_value=initial):
            self.assertEqual(source, inventory.verify_observation(record, value, "repo", "a", "phase", "/run/contract",
                                                                   "checkpoint", workflow=self.facade))
            with self.assertRaises(ValueError):
                inventory.verify_observation({**record, "phase_id": "other"}, value, "repo", "a", "phase", "/run/contract",
                                             "checkpoint", workflow=self.facade)
