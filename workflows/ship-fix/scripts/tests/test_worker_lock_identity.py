"""A new worker's retained inode must remain bound to its launch evidence."""

import fcntl
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def load(name):
    path = Path(__file__).resolve().parents[2] / "lib" / (name + ".py")
    spec = importlib.util.spec_from_file_location("ship_test_worker_" + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


identity = load("worker_lock_identity")
journal = load("operation_journal")


class WorkerLockIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.parent = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.parent)
        self.identifier = "auto-preflight-1"
        self.lock = self.directory / (self.identifier + ".lock")
        self.descriptor = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        self.addCleanup(os.close, self.descriptor)
        fcntl.flock(self.descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.contract = "a" * 64

    def create(self, *, guard=lambda _name: None, verify_new=lambda: None):
        return identity.create(self.parent, self.identifier, self.descriptor, self.contract,
                               journal=journal, guard=guard, verify_new=verify_new)

    def verify(self, digest, *, guard=lambda _name: None, contract=None):
        return identity.verify(self.parent, self.identifier, self.descriptor, digest, contract or self.contract,
                               journal=journal, guard=guard)

    def test_create_and_verify_retain_the_held_inode(self):
        digest = self.create()
        record = self.verify(digest)
        self.assertEqual(os.fstat(self.descriptor).st_ino, record["inode"])
        self.assertEqual(os.stat(self.lock).st_ino, os.stat(self.directory / record["anchor"]).st_ino)

    def test_replaced_named_lock_does_not_confirm_the_original_worker(self):
        digest = self.create()
        self.lock.unlink()
        self.lock.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.verify(digest)

    def test_replaced_anchor_does_not_confirm_the_original_worker(self):
        digest = self.create()
        anchor = self.directory / (self.identifier + "-worker-lock")
        anchor.unlink()
        anchor.touch(mode=0o600)
        with self.assertRaisesRegex(ValueError, "identity changed"):
            self.verify(digest)

    def test_replaced_binding_and_different_contract_are_rejected(self):
        digest = self.create()
        with self.assertRaisesRegex(ValueError, "binding changed"):
            self.verify(digest, contract="b" * 64)
        (self.directory / (self.identifier + "-worker-lock.json")).write_text("{}\n")
        with self.assertRaisesRegex(ValueError, "binding changed"):
            self.verify(digest)

    def test_binding_replaced_after_open_is_rejected(self):
        digest = self.create()
        binding = self.directory / (self.identifier + "-worker-lock.json")
        original_open = journal.open_at
        def open_and_replace(parent, name):
            handle = original_open(parent, name)
            binding.rename(binding.with_suffix(".old"))
            binding.write_text("{}\n")
            return handle
        with patch.object(journal, "open_at", side_effect=open_and_replace):
            with self.assertRaisesRegex(ValueError, "binding changed"):
                self.verify(digest)

    def test_binding_modified_in_place_during_verification_is_rejected(self):
        digest = self.create()
        binding = self.directory / (self.identifier + "-worker-lock.json")
        original_check = identity._lock_identity
        calls = []
        def mutate_after_read(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                binding.write_text("{}\n")
            return original_check(*args, **kwargs)
        with patch.object(identity, "_lock_identity", side_effect=mutate_after_read):
            with self.assertRaisesRegex(ValueError, "binding changed"):
                self.verify(digest)

    def test_lock_replaced_between_name_observations_is_rejected(self):
        digest = self.create()
        original_stat = os.stat
        replaced = []
        def replace_when_anchor_is_checked(path, *args, **kwargs):
            if path == self.identifier + "-worker-lock" and not replaced:
                replaced.append(True)
                self.lock.unlink()
                self.lock.touch(mode=0o600)
            return original_stat(path, *args, **kwargs)
        with patch.object(identity.os, "stat", side_effect=replace_when_anchor_is_checked):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                self.verify(digest)

    def test_lock_permissions_changed_during_verification_are_rejected(self):
        digest = self.create()
        original_stat = os.stat
        changed = []
        def chmod_when_anchor_is_checked(path, *args, **kwargs):
            if path == self.identifier + "-worker-lock" and not changed:
                changed.append(True)
                os.fchmod(self.descriptor, 0o644)
            return original_stat(path, *args, **kwargs)
        with patch.object(identity.os, "stat", side_effect=chmod_when_anchor_is_checked):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                self.verify(digest)

    def test_source_replaced_before_anchor_link_cannot_admit_a_worker(self):
        link = os.link
        def replace_before_link(source, destination, **kwargs):
            self.lock.unlink()
            self.lock.touch(mode=0o600)
            return link(source, destination, **kwargs)
        with patch.object(identity.os, "link", side_effect=replace_before_link):
            with self.assertRaisesRegex(ValueError, "identity changed"):
                self.create()
        self.assertTrue((self.directory / (self.identifier + "-worker-lock")).exists())
        self.assertFalse((self.directory / (self.identifier + "-worker-lock.json")).exists())
        with self.assertRaises(ValueError):
            self.create()

    def test_guard_rejects_excluded_binding_before_publication(self):
        def guard(name):
            if name.endswith("-worker-lock.json"):
                raise PermissionError("excluded")
        with self.assertRaisesRegex(PermissionError, "excluded"):
            self.create(guard=guard)
        self.assertEqual([self.lock.name], sorted(p.name for p in self.directory.iterdir()))

    def test_guard_rejects_excluded_binding_before_opening_it(self):
        digest = self.create()
        def guard(name):
            if name.endswith("-worker-lock.json"):
                raise PermissionError("excluded")
        with patch.object(journal, "open_at", wraps=journal.open_at) as opened:
            with self.assertRaisesRegex(PermissionError, "excluded"):
                self.verify(digest, guard=guard)
            opened.assert_not_called()

    def test_prior_artifacts_cannot_be_retrofitted(self):
        (self.directory / (self.identifier + "-worker-request.json")).write_text("{}")
        def verify_new():
            if (self.directory / (self.identifier + "-worker-request.json")).exists():
                raise ValueError("prior request")
        with self.assertRaisesRegex(ValueError, "prior request"):
            self.create(verify_new=verify_new)
        self.assertFalse((self.directory / (self.identifier + "-worker-lock")).exists())

    def test_failed_publication_preserves_partial_anchor_and_cannot_retry(self):
        calls = []
        def verify_new():
            calls.append(None)
            if len(calls) == 2:
                raise ValueError("operation appeared")
        with self.assertRaisesRegex(ValueError, "operation appeared"):
            self.create(verify_new=verify_new)
        self.assertTrue((self.directory / (self.identifier + "-worker-lock")).exists())
        self.assertFalse((self.directory / (self.identifier + "-worker-lock.json")).exists())
        with self.assertRaises(ValueError):
            self.create()

    def test_symlink_cannot_substitute_for_original_lock(self):
        self.lock.unlink()
        self.lock.symlink_to(self.directory / "elsewhere")
        with self.assertRaises(ValueError):
            self.create()


if __name__ == "__main__":
    unittest.main()
