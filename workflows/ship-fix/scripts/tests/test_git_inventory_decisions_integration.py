"""Source-inventory decisions with independent filesystem paths."""

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lifecycle_context import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_worktree_inventory.py"
spec = importlib.util.spec_from_file_location("git_inventory_decisions", path)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)
spec = importlib.util.spec_from_file_location("git_inventory_author_decisions", path.with_name("git_initial_author.py"))
author = importlib.util.module_from_spec(spec)
spec.loader.exec_module(author)


class GitInventoryDecisionsIntegrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="git-inventory-decisions-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.repo = root / "source"
        self.repo.mkdir()
        (self.repo / "source.txt").write_text("before\n")
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        self.contract = str(root / "run-1/contract.json")

    def test_first_touch_does_not_claim_recorded_unowned_user_work(self):
        names = workflow.state.PathNames(self.repo)
        current = {"kind": "file", "sha256": "user-work", "execute_bits": 0}
        record = {"source": {"files": {"ignored.txt": current}}, "unowned_paths": ["ignored.txt"]}
        with self.assertRaisesRegex(ValueError, "unresolved user work"):
            author.require_first_touch(record, "ignored.txt", current, names=names, state=workflow.state, require=workflow.require)
        record["unowned_paths"] = []
        author.require_first_touch(record, "ignored.txt", current, names=names, state=workflow.state, require=workflow.require)
        with self.assertRaisesRegex(ValueError, "changed after its recorded state"):
            author.require_first_touch(record, "ignored.txt", {"kind": "missing"}, names=names,
                                       state=workflow.state, require=workflow.require)

    def test_locked_preflight_rejects_an_ignored_file_changed_after_phase_start(self):
        value = {"repo_paths": {"api": str(self.repo)}}
        facade = type("Facade", (), {"state": workflow.state, "require": staticmethod(workflow.require),
                                     "repo_read_excludes": staticmethod(lambda *args: [])})()
        before = {"repo_path": str(self.repo), "head": None, "files": {}}
        after = {"repo_path": str(self.repo), "head": None,
                 "files": {"ignored.txt": {"kind": "file", "sha256": "user", "execute_bits": 0}}}
        with patch.object(author, "verify", return_value=before), patch.object(author.inventory, "capture", return_value=after):
            with self.assertRaisesRegex(ValueError, "changed after phase start"):
                author.require_current({}, self.contract, value, "api", "phase", workflow=facade)

    def test_repair_preflight_allows_only_a_bound_partial_retry(self):
        root = str(self.repo.resolve())
        before_file = {"kind": "file", "sha256": "before", "execute_bits": 0}
        after_file = {"kind": "file", "sha256": "after", "execute_bits": 0}
        def manifest(files):
            data = {"repo_path": root, "head": None, "files": files}
            return {**data, "fingerprint": workflow.state.digest(data)}
        before = manifest({"source.txt": before_file})
        after = manifest({"source.txt": after_file})
        recorded = {"source": before, "unowned_paths": []}
        with self.assertRaisesRegex(ValueError, "changed after its recorded state"):
            author.require_repair_predecessor(recorded, after, state=workflow.state, read_excludes=[], require=workflow.require)
        decision = {"scope": ["source.txt"], "source": after}
        author.require_repair_predecessor(recorded, after, state=workflow.state, read_excludes=[],
                                          require=workflow.require, decision=decision)
        extra = manifest({"source.txt": after_file, "ignored.txt": after_file})
        with self.assertRaisesRegex(ValueError, "outside its recorded scope"):
            author.require_repair_predecessor(recorded, extra, state=workflow.state, read_excludes=[],
                                              require=workflow.require, decision=decision)
        with self.assertRaisesRegex(ValueError, "unresolved user work"):
            author.require_repair_predecessor({**recorded, "unowned_paths": ["source.txt"]}, after,
                                              state=workflow.state, read_excludes=[], require=workflow.require, decision=decision)

    def test_unowned_paths_outside_the_scoped_git_capture_remain_protected(self):
        root = str(self.repo.resolve())
        def manifest(files):
            data = {"repo_path": root, "head": None, "files": files}
            return {**data, "fingerprint": workflow.state.digest(data)}
        source = {"kind": "file", "sha256": "source", "execute_bits": 0}
        output = {"kind": "file", "sha256": "output", "execute_bits": 0}
        before = manifest({"source.txt": source})
        after = manifest({"source.txt": source, "tracked.txt": output, "generated.log": output})
        scoped = manifest({"source.txt": source, "tracked.txt": output})
        self.assertEqual((["tracked.txt"], ["generated.log"]), inventory.classify_unowned(
            before, after, ["source.txt"], scoped, state=workflow.state))

    def test_only_previously_protected_invisible_drift_is_allowed(self):
        root = str(self.repo.resolve())
        def manifest(files):
            data = {"repo_path": root, "head": None, "files": files}
            return {**data, "fingerprint": workflow.state.digest(data)}
        original = {"kind": "file", "sha256": "original", "execute_bits": 0}
        changed = {"kind": "file", "sha256": "changed", "execute_bits": 0}
        before = manifest({"source.txt": original, "generated.log": original})
        after = manifest({"source.txt": original, "generated.log": changed})
        scoped = manifest({"source.txt": original})
        author.require_protected_drift(before, after, ["generated.log"], scoped, state=workflow.state,
                                       read_excludes=[], require=workflow.require)
        with self.assertRaisesRegex(ValueError, "outside protected paths"):
            author.require_protected_drift(before, after, [], scoped, state=workflow.state,
                                           read_excludes=[], require=workflow.require)
        visible = manifest({"source.txt": original, "generated.log": changed})
        with self.assertRaisesRegex(ValueError, "outside protected paths"):
            author.require_protected_drift(before, after, ["generated.log"], visible, state=workflow.state,
                                           read_excludes=[], require=workflow.require)

    def test_retry_rejects_user_edit_after_the_recorded_boundary(self):
        root = str(self.repo.resolve())
        def manifest(content):
            data = {"repo_path": root, "head": None, "files": {"user.txt":
                {"kind": "file", "sha256": content, "execute_bits": 0}}}
            return {**data, "fingerprint": workflow.state.digest(data)}
        recorded, changed = manifest("recorded"), manifest("user-change")
        author.require_retry_boundary(recorded, recorded, state=workflow.state, read_excludes=[], require=workflow.require)
        with self.assertRaisesRegex(ValueError, "retry source changed"):
            author.require_retry_boundary(recorded, changed, state=workflow.state, read_excludes=[], require=workflow.require)
