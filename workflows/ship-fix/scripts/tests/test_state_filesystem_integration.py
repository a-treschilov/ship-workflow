"""Capture source, preserve filesystem links and validate serialized manifests."""

import os
from pathlib import Path
import tempfile
import unittest

from state_fixtures import state


class StateFilesystemIntegrationTests(unittest.TestCase):
    def test_pinned_baseline_preserves_allowed_symlink(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as directory:
            root = Path(directory).resolve()
            repo, base = root / "repo", root / "baselines"
            repo.mkdir()
            (repo / "source.txt").write_text("original\n")
            (repo / "link").symlink_to("source.txt")
            policy = ((str(repo), ("private",)),)
            state.baseline(repo, base, "link", pinned_directory=base.resolve(), policies=policy)
            self.assertTrue((base / "link").is_symlink())
            self.assertEqual("source.txt", os.readlink(base / "link"))

    def test_non_git_requires_scope(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as directory:
            plain = Path(directory).resolve() / "plain"
            plain.mkdir()
            (plain / "nginx.conf").write_text("config")
            with self.assertRaises(ValueError):
                state.capture(plain, [])
            self.assertIn("nginx.conf", state.capture(plain, ["nginx.conf"])["files"])

    def test_manifest_tampering_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as directory:
            path = Path(directory) / "manifest.json"
            payload = {"repo_path": "/repo", "head": "git-head", "files": {
                "source.txt": {"kind": "file", "sha256": "a" * 64}}}
            value = {**payload, "fingerprint": state.digest(payload)}
            state.write_once(path, value)
            self.assertEqual(value, state.checked_manifest(path))
            value["files"]["source.txt"]["sha256"] = "tampered"
            path.unlink()
            state.write_once(path, value)
            with self.assertRaisesRegex(ValueError, "Invalid manifest fingerprint"):
                state.checked_manifest(path)
