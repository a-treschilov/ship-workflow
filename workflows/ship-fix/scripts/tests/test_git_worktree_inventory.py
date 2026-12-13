"""A complete Git worktree inventory must include ignored user data safely."""

import importlib.util
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_worktree_inventory.py"
spec = importlib.util.spec_from_file_location("ship_test_git_worktree_inventory", path)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)
class GitWorktreeInventoryTests(LifecycleFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        def git(*args):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)
        git("init", "-q")
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        git("add", "--", "source.txt", ".gitignore")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def snapshot(self):
        return inventory.capture(self.repo, self.run, self.c, "api", workflow=workflow)

    def test_includes_ignored_user_work_and_observes_special_entries_without_opening_them(self):
        (self.repo / "ignored.txt").write_text("user work\n")
        fifo = self.repo / "runtime.fifo"
        os.mkfifo(fifo)
        original = workflow.state.capture_open
        def checked(path, *args, **kwargs):
            if Path(path) == fifo.resolve():
                raise AssertionError("FIFO contents must not be opened")
            return original(path, *args, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=checked):
            snapshot = self.snapshot()
        inventory.validate_manifest(snapshot, state=workflow.state)
        self.assertIn("ignored.txt", snapshot["files"])
        self.assertEqual("special", snapshot["files"]["runtime.fifo"]["kind"])
        self.assertFalse(any(path == ".git" or path.startswith(".git/") for path in snapshot["files"]))
        self.assertEqual(40, len(snapshot["head"]))

    def test_refuses_a_non_git_repository(self):
        other = self.root / "other"
        other.mkdir()
        value = {**self.c, "repo_paths": {"api": str(other)}}
        with self.assertRaisesRegex(ValueError, "requires a Git repository"):
            inventory.capture(other, self.run, value, "api", workflow=workflow)

    def test_linked_git_worktree_preserves_ignored_user_content(self):
        linked = self.root / "linked-worktree"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "fixture-linked", str(linked)],
                       check=True, capture_output=True)
        (linked / "ignored.txt").write_text("linked user work\n")
        value = {**self.c, "repo_paths": {"api": str(linked)}, "_contract_path": str(self.contract)}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        candidate = inventory.prepare_or_reuse(linked, self.run, value, "api", workflow=workflow, journal=journal)
        self.assertEqual("linked user work\n", (Path(candidate["baseline_dir"]) / "ignored.txt").read_text())
        self.assertEqual("file", candidate["source"]["files"]["ignored.txt"]["kind"])

    def test_expired_deadline_stops_before_reading_git_metadata(self):
        expired = datetime.now(timezone.utc) - timedelta(seconds=1)
        with patch.object(workflow.state, "restricted_git_capture") as capture:
            with self.assertRaisesRegex(TimeoutError, "deadline reached"):
                inventory.capture(self.repo, self.run, self.c, "api", workflow=workflow, deadline=expired)
            capture.assert_not_called()

    def test_git_metadata_case_alias_is_not_scanned_as_user_source(self):
        marker = self.repo / ".git"
        alias = self.repo / ".GiT"
        if not alias.exists():
            self.skipTest("filesystem treats .git and .GiT as distinct")
        temporary = self.repo / "git-marker-temporary"
        marker.rename(temporary)
        temporary.rename(alias)
        snapshot = self.snapshot()
        self.assertFalse(any(path == ".GiT" or path.startswith(".GiT/") for path in snapshot["files"]))

    def test_git_metadata_rename_during_capture_is_not_scanned_as_source(self):
        marker, alias = self.repo / ".git", self.repo / ".GiT"
        if not alias.exists():
            self.skipTest("filesystem treats .git and .GiT as distinct")
        original = workflow.state.restricted_git_capture
        renamed = []
        def capture_then_rename(*args, **kwargs):
            result = original(*args, **kwargs)
            if not renamed:
                temporary = self.repo / "git-marker-temporary"
                marker.rename(temporary)
                temporary.rename(alias)
                renamed.append(True)
            return result
        with patch.object(workflow.state, "restricted_git_capture", side_effect=capture_then_rename):
            snapshot = self.snapshot()
        self.assertTrue(renamed)
        self.assertFalse(any(path == ".GiT" or path.startswith(".GiT/") for path in snapshot["files"]))







    def test_candidate_preserves_and_checks_original_ignored_work(self):
        (self.repo / "ignored.txt").write_text("original user work\n")
        value = {**self.c, "_contract_path": str(self.contract)}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        candidate = inventory.prepare_or_reuse(self.repo, self.run, value, "api", workflow=workflow, journal=journal)
        backup = Path(candidate["baseline_dir"]) / "ignored.txt"
        self.assertEqual("original user work\n", backup.read_text())
        reused = inventory.prepare_or_reuse(self.repo, self.run, value, "api", workflow=workflow, journal=journal)
        self.assertEqual(candidate["inventory_path"], reused["inventory_path"])
        (self.repo / "ignored.txt").write_text("author change\n")
        self.assertEqual("original user work\n", backup.read_text())
        inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api", workflow=workflow, journal=journal)
        backup.write_text("tampered\n")
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api", workflow=workflow, journal=journal)

    def test_excluded_files_are_not_opened_and_concurrent_changes_are_rejected(self):
        secret = self.repo / "private.txt"
        secret.write_text("secret\n")
        self.c["read_excludes"] = {"api": ["private.txt"]}
        original_open = workflow.state.capture_open
        def guarded(path, *args, **kwargs):
            if Path(path) == secret.resolve():
                raise AssertionError("Excluded file was opened")
            return original_open(path, *args, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            snapshot = self.snapshot()
        self.assertNotIn("private.txt", snapshot["files"])
        original_entry = inventory.base.entry_state
        changed = []
        def alter(path, info, **kwargs):
            result = original_entry(path, info, **kwargs)
            if Path(path).resolve() == self.source.resolve() and not changed:
                changed.append(True)
                self.source.write_text("concurrent edit\n")
            return result
        with patch.object(inventory.base, "entry_state", side_effect=alter):
            with self.assertRaisesRegex(ValueError, "changed during inventory"):
                self.snapshot()

    def test_excluded_git_directory_is_never_entered(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("secret\n")
        self.c["read_excludes"] = {"api": ["private"]}
        original_open = workflow.state.open_directory
        def guarded(path, *args, **kwargs):
            if Path(path).resolve() == private.resolve():
                raise AssertionError("Excluded directory was entered")
            return original_open(path, *args, **kwargs)
        original_os_open = os.open
        root_info = self.repo.stat()
        def guarded_os(path, *args, **kwargs):
            if (path == "private" and kwargs.get("dir_fd") is not None
                    and os.path.samestat(os.fstat(kwargs["dir_fd"]), root_info)):
                raise AssertionError("Excluded directory was entered through a descriptor")
            return original_os_open(path, *args, **kwargs)
        with patch.object(workflow.state, "open_directory", side_effect=guarded), patch.object(os, "open", side_effect=guarded_os):
            snapshot = self.snapshot()
        self.assertNotIn("private/secret.txt", snapshot["files"])
        value = {**self.c, "read_excludes": {}}
        value = workflow.with_read_policy(value, ((str(self.repo.resolve()), ("private",)),))
        with patch.object(workflow.state, "open_directory", side_effect=guarded), patch.object(os, "open", side_effect=guarded_os):
            inherited = inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
        self.assertNotIn("private/secret.txt", inherited["files"])
        with patch.object(workflow.state, "open_directory", side_effect=guarded), patch.object(os, "open", side_effect=guarded_os):
            scoped = workflow.state.capture(self.repo, ["source.txt"], policies=workflow.read_policy(value))
        self.assertNotIn("private/secret.txt", scoped["files"])
        value = workflow.with_read_policy({**self.c, "read_excludes": {}},
            ((str(self.repo.parent.resolve()), (self.repo.name + "/private",)),))
        with patch.object(workflow.state, "open_directory", side_effect=guarded), patch.object(os, "open", side_effect=guarded_os):
            inherited = inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
        self.assertNotIn("private/secret.txt", inherited["files"])
        with patch.object(workflow.state, "open_directory", side_effect=guarded), patch.object(os, "open", side_effect=guarded_os):
            scoped = workflow.state.capture(self.repo, ["source.txt"], policies=workflow.read_policy(value))
        self.assertNotIn("private/secret.txt", scoped["files"])

    def test_nested_policy_exclusion_is_not_entered_by_git_capture(self):
        nested = self.repo / "nested"
        secret = nested / "secret"
        secret.mkdir(parents=True)
        (secret / "content.txt").write_text("private\n")
        value = workflow.with_read_policy({**self.c, "read_excludes": {}},
                                          ((str(nested.resolve()), ("secret",)),))
        nested_info = nested.stat()
        original_open = os.open

        def guarded_open(path, *args, **kwargs):
            if (path == "secret" and kwargs.get("dir_fd") is not None
                    and os.path.samestat(os.fstat(kwargs["dir_fd"]), nested_info)):
                raise AssertionError("Nested policy exclusion was entered")
            return original_open(path, *args, **kwargs)

        with patch.object(os, "open", side_effect=guarded_open):
            snapshot = inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
            scoped = workflow.state.capture(self.repo, ["source.txt"], policies=workflow.read_policy(value))
        self.assertNotIn("nested/secret/content.txt", snapshot["files"])
        self.assertNotIn("nested/secret/content.txt", scoped["files"])
