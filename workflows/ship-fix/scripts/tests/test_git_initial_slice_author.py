"""Git slice observations bind the source to the original author phase."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from test_slice_recovery import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_initial_slice_author.py"
spec = importlib.util.spec_from_file_location("ship_test_git_initial_slice_author", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class GitInitialSliceAuthorTests(unittest.TestCase):
    def test_observation_binds_phase_genesis_and_source(self):
        data = {"repo_path": "/repo", "head": "head", "files": {}}
        source = {**data, "fingerprint": workflow.state.digest(data)}
        genesis = {"path": "/run/genesis.json", "sha256": "sealed", "source": source}
        facade = SimpleNamespace(state=workflow.state, require=workflow.require, guarded_sha=lambda *args: "contract")
        with patch.object(module.inventory, "genesis", return_value=genesis):
            value = {"run_id": "run"}
            record = module.observation("/run/contract.json", value, "repo", "slice", "phase", source, workflow=facade)
            self.assertEqual(source, module.verify(record, "/run/contract.json", value, "repo", "slice", "phase", workflow=facade))
            with self.assertRaises(ValueError):
                module.verify({**record, "phase_id": "other"}, "/run/contract.json", value, "repo", "slice", "phase", workflow=facade)
            with self.assertRaises(ValueError):
                module.observation("/run/contract.json", value, "repo", "slice", "phase", {**source, "head": "other"}, workflow=facade)
            with self.assertRaises(ValueError):
                module.verify({**record, "source": {**source, "files": {"a.txt": {"kind": "missing"}}}},
                              "/run/contract.json", value, "repo", "slice", "phase", workflow=facade)

    def test_preflight_refuses_a_source_changed_after_phase_start(self):
        value = {"run_id": "run"}
        facade = SimpleNamespace(state=workflow.state, require=workflow.require, repo_read_excludes=lambda *args: [])
        original = {"repo_path": "/repo", "head": "head", "files": {"a.txt": {"kind": "missing"}}}
        current = {"repo_path": "/repo", "head": "head", "files": {"a.txt": {"kind": "file", "sha256": "user"}}}
        with patch.object(module, "verify", return_value=original), patch.object(module.inventory, "capture", return_value=current):
            with self.assertRaisesRegex(ValueError, "changed after phase start"):
                module.require_current({}, "/run/contract.json", value, "repo", "slice", "phase", workflow=facade)
