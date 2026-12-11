"""Git slice baselines preserve user files before an author can write."""

import importlib.util
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from test_slice_recovery import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_slice_baselines.py"
spec = importlib.util.spec_from_file_location("ship_test_git_slice_baselines", path)
baselines = importlib.util.module_from_spec(spec)
spec.loader.exec_module(baselines)


class GitSliceBaselinesTests(unittest.TestCase):
    def test_selects_only_allowed_readable_existing_paths(self):
        root = str(Path("/tmp/project").resolve())
        names = workflow.state.PathNames(root, ["src/a/secret.txt"])
        state = {"kind": "file", "sha256": "fixture", "execute_bits": 0}
        source = {"files": {"src/a/user.txt": state, "src/a/secret.txt": state,
                            "src/b/other.txt": state, "src/a/new.txt": workflow.state.MISSING}}
        facade = SimpleNamespace(state=workflow.state, require=workflow.require, in_scope=workflow.in_scope)
        self.assertEqual(["src/a/user.txt"], baselines.selected(source, ["src/a/**"], names, [], workflow=facade))
        with self.assertRaisesRegex(TimeoutError, "baseline selection"):
            baselines.selected(source, ["src/a/**"], names, [], workflow=facade,
                               deadline=datetime.now(timezone.utc) - timedelta(seconds=1))

    def test_candidate_is_bound_and_detects_backup_tampering(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as scratch:
            base = Path(scratch).resolve()
            root, run = base / "repo", base / "run"
            root.mkdir()
            run.mkdir()
            (root / "a.txt").write_text("original user content\n")
            (root / "b.txt").write_text("other user content\n")
            contract = run / "contract.json"
            contract.write_text("{}")
            source = {"repo_path": str(root), "head": "head", "files": {"a.txt": workflow.state.file_state(root / "a.txt"),
                      "b.txt": workflow.state.file_state(root / "b.txt")}}
            source["fingerprint"] = workflow.state.digest(source)
            genesis = {"source": source}
            genesis_path = run / "genesis.json"
            genesis_path.write_text(json.dumps(genesis))
            def sha(path, value):
                return hashlib.sha256(Path(path).read_bytes()).hexdigest()
            value = {"run_id": "run", "slice_schedules": {"repo": {"path": "/run/schedule"}}}
            descriptor = {"excludes": []}
            facade = SimpleNamespace(state=workflow.state, require=workflow.require, in_scope=workflow.in_scope,
                guarded_resolve=lambda path, value: Path(path).resolve(), guarded_sha=sha,
                guarded_load=lambda path, value: json.loads(Path(path).read_text()),
                slice_source_scope_record=lambda *args: genesis,
                validate_slice_source_scope=lambda *args, **kwargs: None,
                checked_slice_schedule=lambda *args: ({"slices": [{"id": "a", "write_scope": ["a*"]},
                                                                    {"id": "b", "write_scope": ["b*"]}]}, {}),
                source_names=lambda *args: workflow.state.PathNames(root), read_policy=lambda value: [],
                guard_path=lambda path, value: path, guarded_exists=lambda path, value: Path(path).exists())
            journal = SimpleNamespace(publish=lambda path, record, **kwargs: Path(path).write_text(json.dumps(record)))
            prepared = baselines.prepare(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                                         workflow=facade, journal=journal)
            result = baselines.validate(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                                        prepared["path"], prepared["sha256"], workflow=facade)
            self.assertEqual(prepared["baseline_dir"], result["baseline_dir"])
            reused = baselines.prepare_or_reuse(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                                                workflow=facade, journal=journal)
            self.assertEqual(prepared["path"], reused["path"])
            expired = datetime.now(timezone.utc) - timedelta(seconds=1)
            with self.assertRaisesRegex(TimeoutError, "candidate recovery"):
                baselines.prepare_or_reuse(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                                           workflow=facade, journal=journal, deadline=expired)
            (Path(prepared["baseline_dir"]) / "b.txt").write_text("tampered b\n")
            baselines.validate(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                               prepared["path"], prepared["sha256"], workflow=facade, verify_scope=["a*"])
            with self.assertRaisesRegex(ValueError, "baseline changed"):
                baselines.validate(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                                   prepared["path"], prepared["sha256"], workflow=facade, verify_scope=["b*"])
            (Path(prepared["baseline_dir"]) / "b.txt").write_text("other user content\n")
            (root / "a.txt").write_text("author change\n")
            self.assertEqual("original user content\n", (Path(prepared["baseline_dir"]) / "a.txt").read_text())
            (Path(prepared["baseline_dir"]) / "a.txt").write_text("tampered\n")
            with self.assertRaisesRegex(ValueError, "baseline changed"):
                baselines.validate(contract, value, "repo", descriptor, genesis_path, sha(genesis_path, value),
                                   prepared["path"], prepared["sha256"], workflow=facade)

    def test_preserved_baseline_retains_original_user_content(self):
        with tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"]) as scratch:
            root = Path(scratch).resolve() / "repo"
            saved = Path(scratch).resolve() / "baselines"
            root.mkdir()
            saved.mkdir()
            (root / "user.txt").write_text("original user content\n")
            original = workflow.state.file_state(root / "user.txt")
            baselines.base.stage_baseline(root, saved, "user.txt", original, state=workflow.state, guard=lambda item: item)
            (root / "user.txt").write_text("author change\n")
            record = workflow.state.baseline_record(root, saved, "user.txt", guard=lambda item: item, pinned=True)
            self.assertEqual(original, record["state"])
            self.assertEqual("original user content\n", (saved / "user.txt").read_text())
