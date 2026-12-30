"""Mechanical artifact steps for implementer: CLI behaviour on a temporary git checkout."""

import importlib.util
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
SCRIPT = SCRIPTS / "ship_artifacts.py"
spec = importlib.util.spec_from_file_location("artifacts", SCRIPT)
artifacts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(artifacts)


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("SHIP_TEST_TMPDIR"), prefix="artifacts-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src/a.txt").write_text("alpha\n")
        (self.repo / "other.txt").write_text("outside\n")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.email=t@t", "-c", "user.name=t",
                        "commit", "-q", "-m", "init"], check=True)
        # The run directory is named after run_id: workflow.contract refuses any other name.
        self.run_dir = self.root / "run-1"
        self.evidence = self.run_dir / "repo/evidence"
        self.baseline = self.run_dir / "repo/baselines"
        self.touched = self.run_dir / "repo/touched.json"
        self.touched.parent.mkdir(parents=True, exist_ok=True)
        self.touched.write_text("[]\n")
        self.contract = self.run_dir / "contract.json"
        self.contract.write_text(json.dumps({
            "schema_version": 2, "workflow": "fix", "run_id": "run-1", "repos": ["repo"],
            "repo_paths": {"repo": str(self.repo)},
            "telemetry_policy": {"repair_phase_required": True, "end_reason_required": True, "run_local_seals": True},
            "author_rotation": "capsule",
            "criteria": [{"id": "c1", "kind": "empirical", "mandatory": True, "repos": ["repo"],
                          "requirement": "r", "source": "s", "verification": "v",
                          "environment": "scratch", "data_scope": "fixture"}],
            "pre_review_checks": {"repo": [{"id": "c1-check", "kind": "empirical",
                                            "argv": ["python3", "-c", "print('check')"], "verification": "v"}]},
            "required_gates": {"repo": [{"id": "gate.unit", "kind": "empirical",
                                         "argv": ["python3", "-c", "print('gate')"], "verification": "v"}]},
            "preflight_checks": {"repo": [{"id": "env.runtime", "kind": "static", "verification": "inspected"}]},
            "required_passes": {"repo": ["logic"]}, "prerequisites": [], "cross_repo_contracts": [],
            "acceptance": {"original_scenario": "alpha", "expected_behavior": "beta", "non_goals": "none",
                           "mode": "improvement", "criterion_ids": ["c1"]},
        }))
        self.scope = self.run_dir / "scope.json"
        self.scope.write_text(json.dumps(["src/a.txt"]))
        self.task = self.run_dir / "task.json"
        self.task.write_text(json.dumps({
            "contract": str(self.contract), "repo": "repo", "repo_path": str(self.repo),
            "baseline_dir": str(self.baseline), "touched": str(self.touched), "scope_file": str(self.scope),
            "write_scope": ["src"], "evidence_dir": str(self.evidence),
        }))

    def cli(self, *args, task=None):
        return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--task", str(task or self.task), *args],
                              capture_output=True, text=True)

    def init(self, out, *extra):
        return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "init-task", "--contract", str(self.contract),
                               "--repo", "repo", "--touched", str(self.touched), "--baseline", str(self.baseline),
                               "--evidence-dir", str(self.evidence), "--out", str(out), *extra],
                              capture_output=True, text=True)

    def test_task_run_does_not_settle_while_descendant_survives(self):
        pid_file = self.root / "descendant.pid"
        child = "import os,pathlib,time; pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(30)" % str(pid_file)
        parent = ("import subprocess,sys,time; "
                  "subprocess.Popen([sys.executable,'-c',%r], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                  "time.sleep(.2)") % child
        try:
            result = self.cli("run", "lingering", "--", sys.executable, "-c", parent)
            self.assertEqual(0, result.returncode, result.stderr)
            starts = list((self.run_dir / "operations").glob("direct-check-*-start.json"))
            self.assertEqual(1, len(starts))
            identifier = json.loads(starts[0].read_text())["id"]
            self.assertFalse((starts[0].parent / (identifier + "-end.json")).exists())
            os.kill(int(pid_file.read_text()), 0)  # The descendant was actually still alive.
        finally:
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), 9)
                except ProcessLookupError:
                    pass

    def test_backup_streams_large_file_in_bounded_reads(self):
        source = self.repo / "large.bin"
        source.write_bytes(b"x" * (2 * 1024 * 1024 + 17))
        original = artifacts.state.capture_open
        reads = []
        class Reader:
            def __init__(self, handle):
                self.handle = handle
            def __enter__(self):
                self.inner = self.handle.__enter__()
                return self
            def __exit__(self, *args):
                return self.handle.__exit__(*args)
            def read(self, size=-1):
                reads.append(size)
                if size <= 0 or size > 1024 * 1024:
                    raise AssertionError("Unbounded backup read")
                return self.inner.read(size)
            def fileno(self):
                return self.inner.fileno()
        destination = self.root / "backup.bin"
        with patch.object(artifacts.state, "capture_open", side_effect=lambda *a, **k: Reader(original(*a, **k))):
            with destination.open("wb") as writer:
                artifacts.copy_backup(source, writer, ())
        self.assertGreaterEqual(len(reads), 3)
        self.assertEqual(source.read_bytes(), destination.read_bytes())

    def test_backup_does_not_follow_a_symlink_to_excluded_data(self):
        secret = self.repo / "secret"
        secret.mkdir()
        (secret / "private.txt").write_text("private")
        link = self.repo / "link.txt"
        link.symlink_to(secret / "private.txt")
        with (self.root / "backup.bin").open("wb") as writer:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                artifacts.copy_backup(link, writer, ((self.repo, ("secret",)),))

    def test_backup_can_follow_a_permitted_final_symlink(self):
        link = self.repo / "link.txt"
        link.symlink_to(self.repo / "src/a.txt")
        destination = self.root / "backup.bin"
        with destination.open("wb") as writer:
            artifacts.copy_backup(link, writer, ((self.repo, ("secret",)),))
        self.assertEqual("alpha\n", destination.read_text())

    def test_backup_detects_a_source_changed_during_copy(self):
        source = self.repo / "large.bin"
        source.write_bytes(b"x" * (2 * 1024 * 1024))
        class ChangingWriter:
            def __init__(self, handle):
                self.handle = handle
                self.changed = False
            def write(self, data):
                result = self.handle.write(data)
                if not self.changed:
                    self.changed = True
                    source.write_bytes(b"changed")
                return result
        with (self.root / "backup.bin").open("wb") as handle:
            with self.assertRaisesRegex(ValueError, "Source changed during backup"):
                artifacts.copy_backup(source, ChangingWriter(handle), ())

    def test_backup_detects_a_source_path_replaced_during_copy(self):
        source = self.repo / "large.bin"
        source.write_bytes(b"x" * (2 * 1024 * 1024))
        class SwappingWriter:
            def __init__(self, handle):
                self.handle = handle
                self.swapped = False
            def write(self, data):
                result = self.handle.write(data)
                if not self.swapped:
                    self.swapped = True
                    source.rename(self.repo_path / "old.bin")
                    source.write_bytes(b"replacement")
                return result
        with (self.root / "backup.bin").open("wb") as handle:
            writer = SwappingWriter(handle)
            writer.repo_path = self.repo
            with self.assertRaisesRegex(ValueError, "Source changed during backup"):
                artifacts.copy_backup(source, writer, ())

    def test_backup_detects_a_symlink_retargeted_during_copy(self):
        link = self.repo / "link.txt"
        link.symlink_to(self.repo / "src/a.txt")
        other = self.repo / "other.txt"
        class RetargetingWriter:
            def __init__(self, handle):
                self.handle = handle
            def write(self, data):
                result = self.handle.write(data)
                link.unlink()
                link.symlink_to(other)
                return result
        with (self.root / "backup.bin").open("wb") as handle:
            with self.assertRaisesRegex(ValueError, "Source changed during backup"):
                artifacts.copy_backup(link, RetargetingWriter(handle), ())

    def test_begin_edit_refuses_out_of_scope_path(self):
        result = self.cli("begin-edit", "other.txt")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Outside write_scope", result.stderr)
        self.assertEqual(json.loads(self.touched.read_text()), [])
        self.assertFalse((self.run_dir / "activity-started.json").exists())

    def test_invalid_task_preparation_does_not_start_work(self):
        result = self.init(self.run_dir / "tasks/invalid.json")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.run_dir / "activity-started.json").exists())

    def test_task_preparation_refuses_writes_inside_another_run(self):
        other = self.root / "plans/.fix-runs/other"
        other.mkdir(parents=True)
        (other / "setup-replacement.json").write_text("{}")
        target = other / "injected.json"
        result = self.init(self.run_dir / "tasks/invalid.json", "--scope-file", str(self.scope),
                           "--touched", str(target))
        self.assertNotEqual(0, result.returncode)
        self.assertIn("different run", result.stderr)
        self.assertFalse(target.exists())

    def test_begin_edit_refuses_swapped_baseline_directory(self):
        spec = importlib.util.spec_from_file_location("artifact_swap_fixture", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        other = self.root / "plans/.fix-runs/other"
        other.mkdir(parents=True)
        (other / "setup-replacement.json").write_text("{}")
        self.baseline.mkdir(parents=True)
        task = module.task_file(str(self.task))
        original = module.workflow.mark_work_started

        def swap(contract_path, repo):
            original(contract_path, repo)
            self.baseline.rename(self.baseline.with_name("moved-baseline"))
            self.baseline.symlink_to(other, target_is_directory=True)

        with patch.object(module.workflow, "mark_work_started", side_effect=swap):
            with self.assertRaises((ValueError, OSError)):
                module.begin_edit(task, ["src/a.txt"])
        self.assertFalse((other / "src/a.txt").exists())

    def test_generic_baseline_refuses_swapped_directory(self):
        other = self.root / "plans/.fix-runs/other"
        other.mkdir(parents=True)
        (other / "setup-replacement.json").write_text("{}")
        self.baseline.mkdir(parents=True)
        helper = artifacts.state
        original = helper.output_run_root

        def swap(path, policies=()):
            result = original(path, policies)
            self.baseline.rename(self.baseline.with_name("moved-baseline"))
            self.baseline.symlink_to(other, target_is_directory=True)
            return result

        argv = ["ship_state.py", "baseline", "--repo", str(self.repo), "--baseline", str(self.baseline),
                "--path", "src/a.txt"]
        with patch.object(sys, "argv", argv), patch.object(helper, "output_run_root", side_effect=swap):
            with self.assertRaises((ValueError, OSError)):
                helper.main()
        self.assertFalse((other / "src/a.txt").exists())

    def test_declared_store_input_is_bound_by_implementer_run_and_record(self):
        directory = self.root.resolve() / "store"
        directory.mkdir()
        info = directory.stat()
        path = directory / "input.bin"
        path.write_bytes(b"fixture input")
        value = json.loads(self.contract.read_text())
        value["external_stores"] = {"data": {"path": str(directory), "device": info.st_dev, "inode": info.st_ino}}
        check = value["pre_review_checks"]["repo"][0]
        check.update(argv=[sys.executable, "-c", f"assert open({str(path)!r}, 'rb').read() == b'fixture input'"],
                     input_paths=[str(path)], external_input_stores={str(path): "data"})
        self.contract.write_text(json.dumps(value))
        result = self.cli("run", "input", "--check", "c1-check")
        self.assertEqual(0, result.returncode, result.stderr)
        result = self.cli("record", "input", "--claim", "c1=read fixture", "--environment", "scratch",
                          "--data-scope", "fixture")
        self.assertEqual(0, result.returncode, result.stderr)
        record = artifacts.state.load(self.evidence / "records/input.json")
        bindings = record["input_bindings"]
        rows = [artifacts.state.load(bindings[key]["path"])["inputs"] for key in ("before", "after")]
        self.assertEqual(rows[0], rows[1])
        self.assertEqual(artifacts.workflow.sha(path), rows[0][0]["sha256"])
        self.assertNotIn(str(path), record["artifact_hashes"])

    def test_begin_edit_baselines_and_backs_up_before_tracking_changes(self):
        self.assertEqual(self.cli("begin-edit", "src/a.txt").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), [])
        backup = self.evidence / "backups/src/1.a.txt.bak"
        self.assertEqual(backup.read_text(), "alpha\n")
        self.assertTrue((self.baseline / "src/a.txt").is_file())
        # A second edit gets a new backup name; earlier backups are never replaced.
        self.assertEqual(self.cli("begin-edit", "src/a.txt").returncode, 0)
        self.assertTrue((self.evidence / "backups/src/2.a.txt.bak").is_file())
        (self.repo / "src/a.txt").write_text("changed\n")
        self.assertEqual(self.cli("scope-check").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt"])

    def test_scope_check_records_only_observed_changes_and_keeps_confirmed_paths(self):
        original = self.repo / "src/a.txt"
        other = self.repo / "src/new.txt"
        self.assertEqual(self.cli("begin-edit", "src/a.txt", "src/new.txt").returncode, 0)
        self.assertEqual(self.cli("scope-check").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), [])
        original.write_text("temporary\n")
        original.write_text("alpha\n")
        self.assertEqual(self.cli("scope-check").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), [])
        original.rename(other)
        self.assertEqual(self.cli("scope-check").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt", "src/new.txt"])
        other.rename(original)
        self.assertEqual(self.cli("scope-check").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt", "src/new.txt"])
        self.touched.write_text("[]")
        self.assertEqual(self.cli("scope-check").returncode, 0)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt", "src/new.txt"])

    def test_failed_check_scope_preserves_unchanged_original_author_paths(self):
        other = self.repo / "src/b.txt"
        other.write_text("b0\n")
        initial = artifacts.state.capture(self.repo, ["src/a.txt", "src/b.txt"])
        self.assertEqual(self.cli("begin-edit", "src/a.txt", "src/b.txt").returncode, 0)
        (self.repo / "src/a.txt").write_text("a1\n")
        other.write_text("b1\n")
        result = self.cli("scope-check")
        self.assertEqual(0, result.returncode, result.stderr)
        start_source = artifacts.state.capture(self.repo, ["src/a.txt", "src/b.txt"])
        (self.repo / "src/a.txt").write_text("a2\n")
        task = artifacts.task_file(self.task)
        task.update(slice_failed_check=True, slice_id="a", slice_author_phase_id="phase",
                    integration_checkpoint_path="/run/checkpoint", write_scope=["src/a.txt"])
        value = json.loads(self.contract.read_text())
        value["telemetry_policy"]["agent_slice_implementation_required"] = True
        start = {"event": "phase-start", "phase": "review-fix", "phase_id": "phase", "run_id": "run-1",
                 "repo": "repo", "slice_id": "a", "slice_integration_source": {"start_manifest": "/run/source"}}
        events = [(1, self.run_dir / "repo/state-1.json", {"initial_manifest": "/run/initial"})]
        with patch.object(artifacts.workflow, "history", return_value=events), \
             patch.object(artifacts.workflow, "contract", return_value=value), \
             patch.object(artifacts.workflow, "capture_policy", return_value=([], [])), \
             patch.object(artifacts.workflow, "guarded_load", return_value=start), \
             patch.object(artifacts.workflow, "manifest", return_value=start_source), \
             patch.object(artifacts.state, "checked_manifest", return_value=initial), \
             patch.object(artifacts, "integration_context"):
            artifacts.scope_check(task)
            other.write_text("unauthorized\n")
            with self.assertRaisesRegex(ValueError, "Outside write_scope"):
                artifacts.scope_check(task)

    def test_failed_check_scope_preserves_original_author_deletion(self):
        other = self.repo / "src/b.txt"
        other.write_text("b0\n")
        initial = artifacts.state.capture(self.repo, ["src/a.txt", "src/b.txt"])
        self.assertEqual(self.cli("begin-edit", "src/a.txt", "src/b.txt").returncode, 0)
        (self.repo / "src/a.txt").write_text("a1\n")
        other.unlink()
        result = self.cli("scope-check")
        self.assertEqual(0, result.returncode, result.stderr)
        start_source = artifacts.state.capture(self.repo, ["src/a.txt", "src/b.txt"])
        (self.repo / "src/a.txt").write_text("a2\n")
        task = artifacts.task_file(self.task)
        task.update(slice_failed_check=True, slice_id="a", slice_author_phase_id="phase",
                    integration_checkpoint_path="/run/checkpoint", write_scope=["src/a.txt"])
        value = json.loads(self.contract.read_text())
        value["telemetry_policy"]["agent_slice_implementation_required"] = True
        start = {"event": "phase-start", "phase": "review-fix", "phase_id": "phase", "run_id": "run-1",
                 "repo": "repo", "slice_id": "a", "slice_integration_source": {"start_manifest": "/run/source"}}
        events = [(1, self.run_dir / "repo/state-1.json", {"initial_manifest": "/run/initial"})]
        with patch.object(artifacts.workflow, "history", return_value=events), \
             patch.object(artifacts.workflow, "contract", return_value=value), \
             patch.object(artifacts.workflow, "capture_policy", return_value=([], [])), \
             patch.object(artifacts.workflow, "guarded_load", return_value=start), \
             patch.object(artifacts.workflow, "manifest", return_value=start_source), \
             patch.object(artifacts.state, "checked_manifest", return_value=initial), \
             patch.object(artifacts, "integration_context"):
            artifacts.scope_check(task)
            other.write_text("unauthorized\n")
            with self.assertRaisesRegex(ValueError, "Outside write_scope"):
                artifacts.scope_check(task)

    def test_expired_deadline_does_not_start_artifact_work(self):
        marker = self.run_dir / "activity-started.json"
        with self.assertRaisesRegex(TimeoutError, "deadline"):
            artifacts.workflow.mark_work_started(str(self.contract), "repo",
                deadline=datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertFalse(marker.exists())

    def test_scope_check_refuses_modified_first_touch_backup(self):
        self.assertEqual(self.cli("begin-edit", "src/a.txt").returncode, 0)
        (self.repo / "src/a.txt").write_text("changed\n")
        (self.baseline / "src/a.txt").write_text("changed\n")
        result = self.cli("scope-check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("baseline", result.stderr.lower())
        self.assertEqual(json.loads(self.touched.read_text()), [])

    def test_begin_edit_rejects_late_baseline_from_review(self):
        contract = json.loads(self.contract.read_text())
        contract["from_review"] = True
        self.contract.write_text(json.dumps(contract))
        initial = self.run_dir / "repo/initial.json"
        initial.write_text(json.dumps(artifacts.state.capture(self.repo, ["src/a.txt"])))
        (self.run_dir / "repo/state-1.json").write_text(json.dumps({
            "status": "initialized", "initial_manifest": str(initial), "source_scope": [], "excludes": []}))
        (self.repo / "src/a.txt").write_text("already changed\n")
        result = self.cli("begin-edit", "src/a.txt")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("First-touch baseline differs from run start", result.stderr)
        self.assertFalse((self.baseline / "src/a.txt").exists())

    def test_scope_check_refuses_deleted_preparation_journal(self):
        self.assertEqual(self.cli("begin-edit", "src/a.txt").returncode, 0)
        (self.repo / "src/a.txt").write_text("changed\n")
        journal = self.touched.parent / ".touched.json.ship-touched"
        shutil.rmtree(journal)
        result = self.cli("scope-check")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("journal is missing", result.stderr)

    def test_scope_violation_does_not_forget_observed_authorized_edit(self):
        self.assertEqual(self.cli("begin-edit", "src/a.txt").returncode, 0)
        (self.repo / "src/a.txt").write_text("changed\n")
        (self.repo / "other.txt").write_text("foreign\n")
        result = self.cli("scope-check")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("OUTSIDE write_scope", result.stdout)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt"])
        (self.repo / "src/a.txt").write_text("alpha\n")
        (self.repo / "other.txt").write_text("outside\n")
        self.assertEqual(0, self.cli("scope-check").returncode)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt"])

    def test_scope_check_confirms_changes_in_initialized_non_git_source(self):
        shutil.rmtree(self.repo / ".git")
        initial = self.run_dir / "repo/initial.json"
        initial.write_text(json.dumps(artifacts.state.capture(self.repo, ["src/a.txt"])))
        (self.run_dir / "repo/state-1.json").write_text(json.dumps({
            "status": "initialized", "initial_manifest": str(initial), "source_scope": ["src/a.txt"],
            "excludes": []}))
        self.assertEqual(self.cli("begin-edit", "src/a.txt").returncode, 0)
        (self.repo / "src/a.txt").write_text("changed\n")
        result = self.cli("scope-check")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(json.loads(self.touched.read_text()), ["src/a.txt"])

    def test_check_refuses_new_prepared_ignored_file_created_during_command(self):
        (self.repo / ".gitignore").write_text("src/ignored.txt\n")
        self.assertEqual(self.cli("begin-edit", "src/ignored.txt").returncode, 0)
        result = self.cli("run", "creates-file", "--", sys.executable, "-c",
                          "from pathlib import Path; Path('src/ignored.txt').write_text('new')")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("prepared path changed during the check", result.stderr)

    def test_check_file_flags_inflation_against_backup(self):
        self.cli("begin-edit", "src/a.txt")
        (self.repo / "src/a.txt").write_text("x" * 2_000_000)
        result = self.cli("check-file", "src/a.txt")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Suspicious growth", result.stderr)

    def test_run_writes_log_and_never_overwrites(self):
        result = self.cli("run", "r1", "--", "python3", "-c", "print('hello')")
        self.assertEqual(result.returncode, 0, result.stderr)
        log = (self.evidence / "logs/r1.log").read_text()
        self.assertIn("hello", log)
        self.assertIn("EXIT=0", log)
        again = self.cli("run", "r1", "--", "python3", "-c", "print('other')")
        self.assertEqual(again.returncode, 2)
        self.assertIn("already exists", again.stderr)

    def test_run_respects_initialized_exclusions(self):
        ignored = self.repo / "generated"
        ignored.mkdir()
        (ignored / "output.txt").write_text("output")
        (self.run_dir / "repo/state-1.json").write_text(json.dumps({
            "status": "initialized", "source_scope": ["src/a.txt"], "excludes": ["generated"]}))
        result = self.cli("run", "excluded", "--", "python3", "-c", "print('ok')")
        self.assertEqual(result.returncode, 0, result.stderr)
        for suffix in ("before", "after"):
            manifest = json.loads((self.evidence / f"runs/excluded-{suffix}.json").read_text())
            self.assertNotIn("generated/output.txt", manifest["files"])
            self.assertIn("src/a.txt", manifest["files"])

    def test_scope_check_ignores_unchanged_preexisting_wip(self):
        (self.repo / "other.txt").write_text("existing work\n")
        initial = self.run_dir / "repo/initial.json"
        initial.write_text(json.dumps(artifacts.state.capture(self.repo, ["src/a.txt"])))
        (self.run_dir / "repo/state-1.json").write_text(json.dumps({
            "status": "initialized", "initial_manifest": str(initial), "source_scope": [], "excludes": []}))
        result = self.cli("scope-check")
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.repo / "other.txt").write_text("changed again\n")
        result = self.cli("scope-check")
        self.assertEqual(result.returncode, 2)
        self.assertIn("other.txt", result.stdout)

    def test_scope_check_rejects_excluded_gitdir_symlink_before_probe(self):
        root = self.repo.resolve()
        private = root / "private"
        (root / ".git").rename(private)
        (root / ".git").symlink_to("private", target_is_directory=True)
        lstat = Path.lstat

        def guarded(path):
            self.assertFalse(path.is_relative_to(private), "scope-check probed excluded Git metadata")
            return lstat(path)

        with patch.object(Path, "lstat", guarded):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                artifacts.scope_check({"repo_path": str(root), "read_excludes": ["private"]})

    def test_capture_read_exclusion_skips_tracked_and_untracked(self):
        (self.repo / "secret").mkdir()
        (self.repo / "secret/private.txt").write_text("private")
        subprocess.run(["git", "-C", str(self.repo), "add", "secret/private.txt"], check=True)
        result = artifacts.state.capture(self.repo, ["src/a.txt"], read_excludes=["secret"])
        self.assertNotIn("secret/private.txt", result["files"])
        with self.assertRaisesRegex(ValueError, "read_excludes"):
            artifacts.state.capture(self.repo, ["secret/private.txt"], read_excludes=["secret"])

    def test_capture_does_not_open_excluded_directory(self):
        secret = self.repo / "secret"
        secret.mkdir()
        (secret / "untracked.txt").write_text("private")
        scan = os.scandir

        def guarded(path):
            if not isinstance(path, int):
                self.assertFalse(Path(path) == secret or secret in Path(path).parents,
                                 "capture traversed excluded directory")
            return scan(path)

        with patch.object(artifacts.state.os, "scandir", side_effect=guarded):
            manifest = artifacts.state.capture(self.repo, ["src/a.txt"], read_excludes=["secret"])
        self.assertNotIn("secret/untracked.txt", manifest["files"])
        self.assertIn("secret/untracked.txt", artifacts.state.capture(self.repo, ["src/a.txt"])["files"])

    def test_capture_exclusion_is_literal_and_respects_gitignore(self):
        (self.repo / "private[1]").mkdir()
        (self.repo / "private[1]" / "tracked.txt").write_text("private")
        (self.repo / "private1").mkdir()
        (self.repo / "private1" / "visible.txt").write_text("visible")
        (self.repo / ".gitignore").write_text("ignored/\n")
        (self.repo / "ignored").mkdir()
        (self.repo / "ignored" / "hidden.txt").write_text("ignored")
        subprocess.run(["git", "-C", str(self.repo), "add", ":(literal)private[1]/tracked.txt"], check=True)
        result = artifacts.state.capture(self.repo, ["src/a.txt"], read_excludes=["private[1]"])
        self.assertNotIn("private[1]/tracked.txt", result["files"])
        self.assertIn("private1/visible.txt", result["files"])
        self.assertNotIn("ignored/hidden.txt", result["files"])

    def test_exclusion_guard_stops_symlink_before_forbidden_target(self):
        secret = self.repo / "secret"
        secret.mkdir()
        (secret / "private.txt").write_text("private")
        (self.repo / "alias").symlink_to(secret, target_is_directory=True)
        original = Path.lstat

        def guarded(path, *args, **kwargs):
            self.assertFalse(path == secret or secret in path.parents, "probed forbidden target")
            return original(path, *args, **kwargs)

        with patch.object(Path, "lstat", guarded):
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                artifacts.state.guard_excluded_path(self.repo / "alias/private.txt", self.repo, ["secret"])

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "macOS sandbox required")
    def test_capture_with_excluded_directory_denied_to_process_tree(self):
        secret = self.repo / "secret"
        secret.mkdir()
        (secret / "private.txt").write_text("private")
        subprocess.run(["git", "-C", str(self.repo), "add", "secret/private.txt"], check=True)
        (secret / "untracked.txt").write_text("private")
        profile = '(version 1)(allow default)(deny file-read* (subpath ' + json.dumps(str(secret.resolve())) + '))'
        code = ("import importlib.util,sys; s=importlib.util.spec_from_file_location('state',sys.argv[1]); "
                "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                "m.capture(sys.argv[2], ['src/a.txt'], read_excludes=['secret'] if sys.argv[3]=='yes' else [])")
        command = ["sandbox-exec", "-p", profile, sys.executable, "-I", "-B", "-c", code,
                   str(SCRIPTS / "ship_state.py"), str(self.repo)]
        good = subprocess.run([*command, "yes"], capture_output=True, text=True)
        self.assertEqual(good.returncode, 0, good.stderr)
        bad = subprocess.run([*command, "no"], capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0, "negative control unexpectedly read forbidden directory")

    def test_matrix_repair_preserves_unmodified_rows(self):
        task = artifacts.task_file(self.task)
        old_rows = [{"criterion_id": "c1", "evidence_paths": ["old"]},
                    {"criterion_id": "c2", "evidence_paths": ["keep"]}]
        base = self.run_dir / "base-matrix.json"
        base.write_text(json.dumps({"schema_version": 2, "run_id": "run-1", "repo": "repo", "criteria": old_rows}))
        records = self.evidence / "records"
        records.mkdir(parents=True)
        (records / "replacement.json").write_text("{}")
        rows = self.run_dir / "replacement.json"
        rows.write_text(json.dumps([{"criterion_id": "c1", "runs": ["replacement"],
                                     "replaces_evidence_paths": ["old"]}]))
        artifacts.matrix(task, str(rows), str(base))
        result = json.loads((self.evidence / "matrix/1.json").read_text())
        self.assertEqual(result["criteria"][1], old_rows[1])
        self.assertEqual(result["criteria"][0]["evidence_paths"], [str(records / "replacement.json")])

    def test_matrix_can_append_only_an_applicable_approved_fix_amendment(self):
        task = artifacts.task_file(self.task)
        base = self.run_dir / "base-matrix.json"
        old = {"criterion_id": "c1", "evidence_paths": ["keep"]}
        base.write_text(json.dumps({"schema_version": 2, "run_id": "run-1", "repo": "repo", "criteria": [old]}))
        rows = self.run_dir / "added-row.json"
        additions = {"_fix_amendments": [{"criteria": [{"id": "c2", "repos": ["repo"]},
                                                         {"id": "other", "repos": ["elsewhere"]}]}]}
        with patch.object(artifacts.workflow, "contract", return_value=additions):
            for identifier in ("unknown", "other"):
                rows.write_text(json.dumps([{"criterion_id": identifier, "runs": []}]))
                with self.assertRaisesRegex(ValueError, "approved fix amendment"):
                    artifacts.matrix(task, str(rows), str(base))
            rows.write_text(json.dumps([{"criterion_id": "c2", "runs": [], "status": "unverified"}]))
            artifacts.matrix(task, str(rows), str(base))
        result = json.loads((self.evidence / "matrix/1.json").read_text())
        self.assertEqual(result["criteria"], [old, {"criterion_id": "c2", "status": "unverified", "evidence_paths": []}])

    def test_run_check_uses_contract_argv_only(self):
        result = self.cli("run", "r2", "--check", "c1-check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.evidence / "runs/r2.json").read_text())["command"],
                         shlex.join(["python3", "-c", "print('check')"]))
        self.assertEqual(self.cli("run", "r3", "--check", "missing").returncode, 2)

    def test_run_refuses_changed_declared_command_before_execution(self):
        task = {"evidence_dir": str(self.evidence), "contract": str(self.contract), "repo": "repo"}
        contract = {"pre_review_checks": {"repo": [{"id": "check", "argv": ["new-command"]}]}}
        boundary = SimpleNamespace(command_sha256=artifacts.command_identity(["original-command"]))
        with patch.object(artifacts, "task_load", return_value=contract), \
             patch.object(artifacts.workflow, "staged_deliverables", return_value=[]), \
             patch.object(artifacts, "bounded_run") as spawn:
            with self.assertRaisesRegex(ValueError, "command changed before execution"):
                artifacts.run(task, "check", [], "check", boundary=boundary)
            spawn.assert_not_called()

    def test_applied_takes_verification_kind_from_review(self):
        findings = self.run_dir / "round-1-findings.json"
        findings.write_text(json.dumps({"schema_version": 2, "run_id": "run-1", "repo": "repo", "round": 1,
                                        "findings": [{"id": "repo-1", "verification_kind": "empirical"}]}))
        task = json.loads(self.task.read_text())
        task.update(findings=str(findings), round_dir=str(self.run_dir), slice_id=None)
        self.task.write_text(json.dumps(task))
        result = self.run_dir / "result.json"
        result.write_text(json.dumps({"applied": [{"id": "repo-1", "verified": "fixed", "runs": []}],
                                      "failed": [], "skipped": []}))
        self.assertEqual(self.cli("applied", str(result)).returncode, 0)
        written = json.loads((self.run_dir / "round-1-applied.json").read_text())
        self.assertEqual(written["applied"][0]["verification_kind"], "empirical")
        bad = self.run_dir / "bad.json"
        bad.write_text(json.dumps({"applied": [{"id": "repo-9", "verified": "x", "runs": []}],
                                   "failed": [], "skipped": []}))
        self.assertEqual(self.cli("applied", str(bad)).returncode, 2)

    def test_capsule_is_sealed_with_the_observed_agent_and_detects_later_change(self):
        self.cli("begin-edit", "src/a.txt")
        draft = self.run_dir / "draft.json"
        fields = {field: [] for field in artifacts.CAPSULE_FIELDS}
        fields["task"] = "fix alpha"
        draft.write_text(json.dumps(fields))
        self.assertEqual(self.cli("capsule", str(draft), "--agent-id", "agent-x").returncode, 0)
        capsule = next((self.evidence / "capsules").glob("1.json"))
        self.assertEqual(json.loads(capsule.read_text())["written_by"], "agent-x")
        same = self.cli("since-capsule", str(capsule))
        self.assertIn("no change since capsule", same.stdout)
        (self.repo / "src/a.txt").write_text("beta\n")
        changed = self.cli("since-capsule", str(capsule))
        self.assertIn("changed since capsule: src/a.txt", changed.stdout)

    def test_named_capsule_recovers_a_partial_publication_without_rewriting(self):
        self.cli("begin-edit", "src/a.txt")
        draft = self.run_dir / "draft.json"
        fields = {field: [] for field in artifacts.CAPSULE_FIELDS}
        fields["task"] = "fix alpha"
        draft.write_text(json.dumps(fields))
        target = self.evidence / "capsules/implement-1.json"
        args = ("capsule", str(draft), "--agent-id", "agent-x", "--out", str(target))
        first = self.cli(*args)
        self.assertEqual(0, first.returncode, first.stderr)
        original, manifest = target.read_bytes(), target.with_name("implement-1.manifest.json").read_bytes()
        target.unlink()  # Simulate interruption after the sidecar was published.
        draft.write_text(json.dumps({**fields, "task": "different draft"}))
        changed_draft = self.cli(*args)
        self.assertEqual(2, changed_draft.returncode)
        self.assertIn("Existing capsule artifact differs", changed_draft.stderr)
        self.assertFalse(target.exists())
        draft.write_text(json.dumps(fields))
        recovered = self.cli(*args)
        self.assertEqual(0, recovered.returncode, recovered.stderr)
        self.assertEqual(original, target.read_bytes())
        self.assertEqual(manifest, target.with_name("implement-1.manifest.json").read_bytes())
        self.assertEqual(0, self.cli(*args).returncode)
        wrong_author = self.cli("capsule", str(draft), "--agent-id", "agent-y", "--out", str(target))
        self.assertEqual(2, wrong_author.returncode)
        self.assertIn("Existing capsule artifact differs", wrong_author.stderr)
        (self.repo / "src/a.txt").write_text("changed\n")
        stale = self.cli(*args)
        self.assertEqual(2, stale.returncode)
        self.assertIn("Existing capsule artifact differs", stale.stderr)
        self.assertEqual(original, target.read_bytes())
        outside = self.cli("capsule", str(draft), "--agent-id", "agent-x", "--out", str(self.run_dir / "outside.json"))
        self.assertEqual(2, outside.returncode)
        self.assertFalse((self.run_dir / "outside.json").exists())

    def test_capsule_publication_guard_preserves_partial_evidence(self):
        self.assertEqual(0, self.cli("begin-edit", "src/a.txt").returncode)
        draft = self.run_dir / "draft.json"
        fields = {field: [] for field in artifacts.CAPSULE_FIELDS}
        fields["task"] = "fix alpha"
        draft.write_text(json.dumps(fields))
        target = self.evidence / "capsules/implement-1.json"
        task = artifacts.task_file(self.task)
        calls = []
        def expire():
            calls.append(True)
            if len(calls) == 2:
                raise TimeoutError("Original deadline reached")
        with self.assertRaisesRegex(TimeoutError, "deadline"):
            artifacts.capsule(task, str(draft), "agent-x", out=str(target), before_link=expire)
        intent = target.with_name("implement-1.intent.json")
        original = intent.read_bytes()
        self.assertFalse(target.with_name("implement-1.manifest.json").exists())
        self.assertFalse(target.exists())
        artifacts.capsule(task, str(draft), "agent-x", out=str(target))
        self.assertEqual(original, intent.read_bytes())
        self.assertTrue(target.exists())

    def test_scope_publication_guard_preserves_prior_scope_and_journal(self):
        scope = self.run_dir / "guarded-scope.json"
        scope.write_text('["original"]\n')
        journal = {"directory": self.run_dir / "guarded-journal"}
        def expire():
            raise TimeoutError("Original deadline reached")
        with self.assertRaisesRegex(TimeoutError, "deadline"):
            artifacts.state.touched_scope.write_record(artifacts.state, journal, "confirmed", "src/a.txt",
                                                       {"path": "src/a.txt"}, (), before_link=expire)
        target = journal["directory"] / "confirmed" / (artifacts.state.digest("src/a.txt") + ".json")
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(TimeoutError, "deadline"):
            artifacts.state.touched_scope.publish(artifacts.state, scope, ["new"], before_replace=expire)
        self.assertEqual(["original"], json.loads(scope.read_text()))

    def test_deadline_guarded_artifact_rejects_unbound_task_before_read(self):
        commands = (["scope-check", "--autonomous-deadline"],
                    ["capsule", "/draft", "--agent-id", "author", "--autonomous-deadline"])
        with patch.object(artifacts, "task_file", side_effect=AssertionError("task read")), \
             patch.object(artifacts, "load_task_input", side_effect=AssertionError("task read")):
            for command in commands:
                with self.subTest(command=command), self.assertRaisesRegex(ValueError, "selected controller binding"):
                    artifacts.main(["--task", "/excluded/task.json", *command])

    def test_capsule_needs_agent_id_and_refuses_bad_drafts(self):
        self.cli("begin-edit", "src/a.txt")
        fields = {field: [] for field in artifacts.CAPSULE_FIELDS}
        draft = self.run_dir / "good.json"
        draft.write_text(json.dumps(fields))
        self.assertEqual(self.cli("capsule", str(draft)).returncode, 2)
        short = self.run_dir / "short.json"
        short.write_text(json.dumps({"task": "x"}))
        result = self.cli("capsule", str(short), "--agent-id", "agent-x")
        self.assertEqual(result.returncode, 2)
        self.assertIn("lacks", result.stderr)
        fields["task"] = "y" * 20000
        big = self.run_dir / "big.json"
        big.write_text(json.dumps(fields))
        self.assertEqual(self.cli("capsule", str(big), "--agent-id", "agent-x").returncode, 2)

    def test_capsule_check_validates_without_writing_and_refuses_binding_fields(self):
        fields = {field: [] for field in artifacts.CAPSULE_FIELDS}
        draft = self.run_dir / "draft.json"
        draft.write_text(json.dumps(fields))
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "capsule-check", str(draft)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.evidence / "capsules").exists())
        fields["written_by"] = "someone-else"
        draft.write_text(json.dumps(fields))
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "capsule-check", str(draft)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("binding fields", result.stderr)

    def test_scope_check_reports_untracked_file_outside_touched(self):
        self.cli("begin-edit", "src/a.txt")
        (self.repo / "src/a.txt").write_text("changed\n")
        self.assertEqual(self.cli("scope-check").returncode, 0)
        (self.repo / "src/stray.txt").write_text("stray\n")
        result = self.cli("scope-check")
        self.assertEqual(result.returncode, 2)
        self.assertIn("NOT in touched: src/stray.txt", result.stdout)

    def test_init_task_repo_task_feeds_the_artifact_steps(self):
        out = self.run_dir / "tasks/t1.json"
        result = self.init(out, "--scope-file", str(self.scope))
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(out.read_text())
        self.assertEqual(task["repo_path"], str(self.repo))
        self.assertEqual(task["write_scope"], ["**"])
        self.assertEqual(self.cli("begin-edit", "src/a.txt", task=out).returncode, 0)
        (self.repo / "src/a.txt").write_text("beta\n")
        self.assertEqual(self.cli("check-file", "src/a.txt", task=out).returncode, 0)
        self.assertEqual(self.cli("run", "c1-pre", "--check", "c1-check", task=out).returncode, 0)
        recorded = self.cli("record", "c1-pre", "--claim", "c1=check passes on the current tree", task=out)
        self.assertEqual(recorded.returncode, 0, recorded.stderr)

    def test_init_task_slice_takes_write_scope_from_the_schedule(self):
        schedule = self.run_dir / "slices-approved.json"
        schedule.write_text(json.dumps({"slices": [{"id": "s1", "write_scope": ["src"]}]}))
        out = self.run_dir / "tasks/s1.json"
        result = self.init(out, "--slice", "s1", "--schedule", str(schedule))
        self.assertEqual(result.returncode, 0, result.stderr)
        task = json.loads(out.read_text())
        self.assertEqual(task["write_scope"], ["src"])
        self.assertEqual(task["slice_id"], "s1")
        self.assertNotIn("scope_file", task)

    def test_init_task_refuses_bad_arguments_and_overwrites(self):
        inside = self.run_dir / "tasks/ok.json"
        self.assertEqual(self.init(inside, "--scope-file", str(self.scope)).returncode, 0)
        result = self.init(inside, "--scope-file", str(self.scope))
        self.assertEqual(result.returncode, 2, "write-once: an existing task file must not be replaced")
        outside = self.root / "outside.json"
        result = self.init(outside, "--scope-file", str(self.scope))
        self.assertEqual(result.returncode, 2)
        self.assertIn("inside the run directory", result.stderr)
        result = self.init(self.run_dir / "tasks/both.json", "--scope-file", str(self.scope), "--slice", "s1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("exactly one", result.stderr)
        result = self.init(self.run_dir / "tasks/none.json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("exactly one", result.stderr)

    def test_task_commands_need_a_task_file(self):
        result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "scope-check"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("--task is required", result.stderr)


if __name__ == "__main__":
    unittest.main()
