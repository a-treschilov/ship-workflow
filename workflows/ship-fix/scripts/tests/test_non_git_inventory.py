"""Inventory all permitted files to detect unregistered non-Git edits."""

from datetime import datetime, timedelta, timezone
import importlib.util
import os
import socket
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lifecycle_fixtures import LifecycleFixture
from lifecycle_context import workflow

MODULE = Path(__file__).resolve().parents[2] / "lib" / "non_git_inventory.py"
spec = importlib.util.spec_from_file_location("non_git_inventory", MODULE)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


class NonGitInventoryTests(LifecycleFixture, unittest.TestCase):
    def snapshot(self):
        return inventory.capture(self.repo, self.run, self.c, "api", workflow=workflow)

    def test_archive_projection_keeps_unrelated_changes_and_requires_guarded_metadata(self):
        plan = self.repo / "plan.md"
        index = self.repo / "README.md"
        plan.write_text("approved")
        index.write_text("index")
        before = self.snapshot()
        plan.unlink()
        archived = self.repo / "done.md"
        archived.write_text("approved")
        index.write_text("updated index")
        after = self.snapshot()
        transaction_path = self.run / "archive" / "transaction.json"
        root = Path(before["repo_path"])
        intent = {"source_path": str(root / plan.name), "destination_path": str(root / archived.name),
                  "updates": [{"path": str(root / index.name)}], "selection_path": str(self.run / "selection.json"),
                  "selection_sha256": "selection-seal"}
        selection_digest = ["selection-seal"]
        def read_record(path, value, *, workflow):
            if Path(path).name == "active-transaction.json":
                return {"transaction_path": str(transaction_path), "transaction_sha256": "sealed"}, "active"
            if Path(path).name == "selection.json":
                return {"result": {"ignored_paths": []}}, selection_digest[0]
            return intent, "sealed"
        module = SimpleNamespace(transaction=SimpleNamespace(read_record=read_record), workflow=object())
        guard = SimpleNamespace(eligible=lambda path, contract, value, *, workflow: True)
        value = {**self.c, "_contract_path": str(self.contract)}
        with patch.object(workflow, "verify_archived_plan", return_value={"status": "archived", "transaction_sha256": "sealed"}), \
             patch.object(workflow, "_archive_history_module", module), patch.object(workflow, "_load_internal", return_value=guard):
            old, new = workflow.non_git_archive_projection(value, "api", before, after)
            self.assertEqual(old, new)
            (self.repo / "unrelated.txt").write_text("untracked")
            old, new = workflow.non_git_archive_projection(value, "api", before, self.snapshot())
            self.assertNotEqual(old, new)
            selection_digest[0] = "tampered"
            with self.assertRaisesRegex(ValueError, "selection changed"):
                workflow.non_git_archive_projection(value, "api", before, after)
            selection_digest[0] = "selection-seal"
            guard.eligible = lambda path, contract, value, *, workflow: False
            with self.assertRaisesRegex(ValueError, "overlaps certified source"):
                workflow.non_git_archive_projection(value, "api", before, after)

    def test_new_unprepared_file_is_distinguished_from_existing_work(self):
        self.source.write_text("existing uncommitted work\n")
        before = self.snapshot()
        (self.repo / "outside.txt").write_text("untracked edit\n")
        after = self.snapshot()
        self.assertEqual(["outside.txt"], inventory.unowned_changes(before, after, ["source.txt"], state=workflow.state))
        self.assertEqual([], inventory.unowned_changes(before, after, ["source.txt", "outside.txt"], state=workflow.state))

    def test_fifo_is_observed_without_opening_it_or_blocking_inventory(self):
        fifo = self.repo / "runtime.fifo"
        os.mkfifo(fifo)
        original = workflow.state.capture_open
        def guarded(path, **kwargs):
            if Path(path) == fifo.resolve():
                raise AssertionError("FIFO contents must never be opened")
            return original(path, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            candidate = self.prepare()
        self.assertEqual("special", candidate["source"]["files"]["runtime.fifo"]["kind"])
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api", workflow=workflow, journal=journal)
        forged = Path(candidate["baseline_dir"]) / "runtime.fifo"
        forged.write_text("forged baseline")
        with self.assertRaisesRegex(ValueError, "special inventory baseline changed"):
            inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api", workflow=workflow, journal=journal)
        forged.unlink()
        fifo.unlink()
        fifo.write_text("replacement")
        self.assertEqual(["runtime.fifo"], inventory.unowned_changes(candidate["source"], self.snapshot(), [], state=workflow.state))

    def test_unix_socket_is_observed_without_opening_it(self):
        path = self.repo / "runtime.sock"
        with socket.socket(socket.AF_UNIX) as server:
            previous = os.open(".", os.O_RDONLY)
            try:
                os.chdir(self.repo)
                server.bind(path.name)
            finally:
                os.fchdir(previous)
                os.close(previous)
            candidate = self.prepare()
            self.assertEqual("special", candidate["source"]["files"]["runtime.sock"]["kind"])

    def test_changed_existing_work_is_not_treated_as_a_new_file(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user work before the run\n")
        before = self.snapshot()
        outside.write_text("author overwrote user work\n")
        after = self.snapshot()
        self.assertEqual(["outside.txt"], inventory.unowned_changes(before, after, ["source.txt"], state=workflow.state))
        self.assertEqual("file", before["files"]["outside.txt"]["kind"])
        self.assertNotEqual(before["files"]["outside.txt"], after["files"]["outside.txt"])

    def test_never_reads_excluded_files_or_follows_symlinks(self):
        secret = self.repo / "private.txt"
        secret.write_text("private\n")
        link = self.repo / "link"
        link.symlink_to(secret)
        self.c["read_excludes"] = {"api": ["private.txt"]}
        original = workflow.state.capture_open
        def guarded(path, **kwargs):
            if Path(path) == secret.resolve():
                raise AssertionError("excluded source was accessed")
            return original(path, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            snapshot = self.snapshot()
        self.assertNotIn("private.txt", snapshot["files"])
        self.assertEqual("symlink", snapshot["files"]["link"]["kind"])

    def test_excluded_child_does_not_hide_its_readable_siblings(self):
        directory = self.repo / "nested"
        directory.mkdir()
        (directory / "private.txt").write_text("private")
        (directory / "visible.txt").write_text("visible")
        self.c["read_excludes"] = {"api": ["nested/private.txt"]}
        snapshot = self.snapshot()
        self.assertIn("nested/visible.txt", snapshot["files"])
        self.assertNotIn("nested/private.txt", snapshot["files"])

    def test_inherited_exclusion_does_not_enter_a_protected_directory(self):
        private = self.repo / "private"
        private.mkdir()
        (private / "secret.txt").write_text("secret")
        value = workflow.with_read_policy({**self.c, "read_excludes": {}},
            ((str(self.repo.parent.resolve()), (self.repo.name + "/private",)),))
        original_open = workflow.state.open_directory
        def guarded(path, *args, **kwargs):
            if Path(path).resolve() == private.resolve():
                raise AssertionError("Excluded directory was entered")
            return original_open(path, *args, **kwargs)
        with patch.object(workflow.state, "open_directory", side_effect=guarded):
            snapshot = inventory.capture(self.repo, self.run, value, "api", workflow=workflow)
        self.assertNotIn("private/secret.txt", snapshot["files"])

    def prepare(self):
        value = {**self.c, "_contract_path": self.contract}
        return inventory.prepare_candidate(self.repo, self.run, value, "api", workflow=workflow,
            journal=workflow.agent_implementation_proof_module.agent.operation_journal)

    def test_existing_unscoped_work_is_preserved_before_author_edits(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user work before the run\n")
        candidate = self.prepare()
        outside.write_text("author overwrite\n")
        self.assertEqual("user work before the run\n", (Path(candidate["baseline_dir"]) / "outside.txt").read_text())

    def test_changed_source_during_staging_does_not_publish_candidate(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user original\n")
        baseline = inventory.stage_baseline
        def changed(root, directory, path, expected, **kwargs):
            if path == "outside.txt":
                outside.write_text("concurrent edit\n")
            return baseline(root, directory, path, expected, **kwargs)
        with patch.object(inventory, "stage_baseline", side_effect=changed), self.assertRaisesRegex(ValueError, "source changed"):
            self.prepare()
        self.assertEqual("concurrent edit\n", outside.read_text())
        self.assertFalse(list((self.run / "inventory-candidates").glob("*/inventory.json")))
        candidate = self.prepare()
        self.assertEqual("concurrent edit\n", (Path(candidate["baseline_dir"]) / "outside.txt").read_text())

    def test_large_baseline_does_not_read_the_source_all_at_once(self):
        large = self.repo / "large.bin"
        large.write_bytes(b"abc" * 1024 * 1024)
        capture_bytes = workflow.state.capture_bytes
        def no_whole_file(path):
            if Path(path).resolve() == large.resolve():
                raise AssertionError("whole source file was read into memory")
            return capture_bytes(path)
        with patch.object(workflow.state, "capture_bytes", side_effect=no_whole_file):
            candidate = self.prepare()
        self.assertEqual(large.stat().st_size, (Path(candidate["baseline_dir"]) / "large.bin").stat().st_size)

    def test_interruption_before_publication_can_be_retried(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user original\n")
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        publish = journal.publish
        def interrupted(path, *args, **kwargs):
            if Path(path).name == "inventory.json":
                raise OSError("simulated interruption")
            return publish(path, *args, **kwargs)
        with patch.object(journal, "publish", side_effect=interrupted), self.assertRaises(OSError):
            self.prepare()
        self.assertFalse(list((self.run / "inventory-candidates").glob("*/inventory.json")))
        candidate = self.prepare()
        self.assertEqual("user original\n", (Path(candidate["baseline_dir"]) / "outside.txt").read_text())
        self.assertEqual("user original\n", outside.read_text())

    def test_baseline_preserves_symlink_without_following_excluded_target(self):
        secret = self.repo / "private.txt"
        secret.write_text("private")
        (self.repo / "link").symlink_to(secret)
        self.c["read_excludes"] = {"api": ["private.txt"]}
        original = workflow.state.capture_open
        def guarded(path, **kwargs):
            if Path(path) == secret.resolve():
                raise AssertionError("excluded source was accessed")
            return original(path, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            candidate = self.prepare()
        link = Path(candidate["baseline_dir"]) / "link"
        self.assertTrue(link.is_symlink())
        self.assertEqual(str(secret), str(link.readlink()))
        self.assertFalse((Path(candidate["baseline_dir"]) / "private.txt").exists())

    def test_candidate_validates_history_and_detects_tampering(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user original\n")
        candidate = self.prepare()
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        def validate(current=False):
            return inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api",
                                                workflow=workflow, journal=journal, current=current)
        self.assertEqual(candidate, validate(current=True))
        outside.write_text("later work\n")
        self.assertEqual(candidate, validate())
        with self.assertRaisesRegex(ValueError, "changed after inventory"):
            validate(current=True)
        (Path(candidate["baseline_dir"]) / "outside.txt").write_text("tampered baseline\n")
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            validate()

    def test_historical_candidate_validation_does_not_read_live_source_files(self):
        candidate = self.prepare()
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        capture_open = workflow.state.capture_open
        source_root = self.repo.resolve()
        def guarded(path, **kwargs):
            if Path(path).is_relative_to(source_root):
                raise AssertionError("historical verification opened live source")
            return capture_open(path, **kwargs)
        with patch.object(workflow.state, "capture_open", side_effect=guarded):
            self.assertEqual(candidate, inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api",
                                                                      workflow=workflow, journal=journal))

    def test_candidate_rejects_a_baseline_replaced_with_a_symlink(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user original\n")
        candidate = self.prepare()
        baseline = Path(candidate["baseline_dir"]) / "outside.txt"
        baseline.unlink()
        external = self.root / "external.txt"
        external.write_text("external user file\n")
        baseline.symlink_to(external)
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api", workflow=workflow, journal=journal)
        self.assertEqual("external user file\n", external.read_text())

    def test_candidate_rejects_noncanonical_record_even_if_json_is_equivalent(self):
        candidate = self.prepare()
        path = Path(candidate["inventory_path"])
        path.write_bytes(path.read_bytes() + b" ")
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        with self.assertRaisesRegex(ValueError, "not canonical"):
            inventory.validate_candidate(path, self.run, value, "api", workflow=workflow, journal=journal)

    def test_candidate_rejects_foreign_paths_and_changed_record(self):
        candidate = self.prepare()
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        with self.assertRaisesRegex(ValueError, "candidate path"):
            inventory.validate_candidate(self.run / "inventory.json", self.run, value, "api", workflow=workflow, journal=journal)
        path = Path(candidate["inventory_path"])
        record = __import__("json").loads(path.read_text())
        record["source"]["fingerprint"] = "0" * 64
        path.write_text(__import__("json").dumps(record, sort_keys=True, ensure_ascii=True) + "\n")
        with self.assertRaisesRegex(ValueError, "inventory source"):
            inventory.validate_candidate(path, self.run, value, "api", workflow=workflow, journal=journal)

    def test_first_touch_is_bound_to_the_complete_initial_snapshot(self):
        outside = self.repo / "outside.txt"
        outside.write_text("user original\n")
        candidate = self.prepare()
        marker = workflow.state.baseline_marker_directory(candidate["baseline_dir"]) / (workflow.state.digest("outside.txt") + ".json")
        record = __import__("json").loads(marker.read_text())
        expected = inventory.require_initial_baseline(candidate["source"], "outside.txt", record, state=workflow.state)
        self.assertEqual("file", expected["kind"])
        forged = {**record, "state": {"kind": "missing"}}
        with self.assertRaisesRegex(ValueError, "complete initial inventory"):
            inventory.require_initial_baseline(candidate["source"], "outside.txt", forged, state=workflow.state)
        missing = {"path": "new.txt", "state": {"kind": "missing"}}
        self.assertEqual(workflow.state.MISSING,
                         inventory.require_initial_baseline(candidate["source"], "new.txt", missing, state=workflow.state))
        with self.assertRaisesRegex(ValueError, "complete initial inventory"):
            inventory.require_initial_baseline(candidate["source"], "new.txt", record, state=workflow.state)

    def test_existing_candidate_files_are_not_overwritten(self):
        nonce = "a" * 32
        target = self.run / "inventory-candidates" / ("candidate-" + nonce) / "baselines/source.txt"
        target.parent.mkdir(parents=True)
        target.write_text("unrelated existing file\n")
        with patch("secrets.token_hex", return_value=nonce), self.assertRaises(FileExistsError):
            self.prepare()
        self.assertEqual("unrelated existing file\n", target.read_text())
        self.assertEqual("before\n", self.source.read_text())

    def test_candidate_recovery_reuses_only_the_matching_source(self):
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        def recover():
            return inventory.prepare_or_reuse(self.repo, self.run, value, "api", workflow=workflow, journal=journal)
        first = recover()
        self.assertEqual(first, recover())
        self.assertEqual(1, len(list((self.run / "inventory-candidates").glob("*/inventory.json"))))
        self.source.write_text("user changed the source\n")
        second = recover()
        self.assertNotEqual(first["inventory_path"], second["inventory_path"])
        self.assertEqual("before\n", (Path(first["baseline_dir"]) / "source.txt").read_text())
        self.assertEqual("user changed the source\n", (Path(second["baseline_dir"]) / "source.txt").read_text())

    def test_candidate_recovery_does_not_ignore_tampered_matching_baseline(self):
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        first = inventory.prepare_or_reuse(self.repo, self.run, value, "api", workflow=workflow, journal=journal)
        (Path(first["baseline_dir"]) / "source.txt").write_text("tampered")
        with self.assertRaisesRegex(ValueError, "baseline changed"):
            inventory.prepare_or_reuse(self.repo, self.run, value, "api", workflow=workflow, journal=journal)
        self.assertEqual(1, len(list((self.run / "inventory-candidates").glob("*/inventory.json"))))

    def test_expired_deadline_does_not_publish_a_candidate(self):
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        with self.assertRaises(TimeoutError):
            inventory.prepare_candidate(self.repo, self.run, value, "api", workflow=workflow, journal=journal,
                                        deadline=datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertFalse(list((self.run / "inventory-candidates").glob("*/inventory.json")))
        self.assertEqual("before\n", self.source.read_text())

    def test_distinct_case_variant_of_git_name_is_not_silently_ignored(self):
        candidate = self.repo / ".Git"
        candidate.write_text("user source")
        if (self.repo / ".git").exists():
            self.skipTest("filesystem treats .Git as .git")
        self.assertIn(".Git", self.snapshot()["files"])

    def test_empty_repository_candidate_has_a_real_baseline_directory(self):
        self.source.unlink()
        candidate = self.prepare()
        self.assertEqual({}, candidate["source"]["files"])
        self.assertTrue(Path(candidate["baseline_dir"]).is_dir())
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        self.assertEqual(candidate, inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api",
                                                                  workflow=workflow, journal=journal, current=True))

    def test_regular_source_files_under_ship_state_are_preserved(self):
        folder = self.repo / ".ship-state"
        folder.mkdir()
        (folder / "settings.json").write_text("user settings")
        candidate = self.prepare()
        copy = Path(candidate["baseline_dir"]) / ".ship-state/settings.json"
        self.assertEqual("user settings", copy.read_text())
        value = {**self.c, "_contract_path": self.contract}
        journal = workflow.agent_implementation_proof_module.agent.operation_journal
        self.assertEqual(candidate, inventory.validate_candidate(candidate["inventory_path"], self.run, value, "api",
                                                                  workflow=workflow, journal=journal))

    def test_baseline_metadata_collision_preserves_source_without_blocking(self):
        folder = self.repo / ".ship-state"
        folder.mkdir()
        collision = folder / (workflow.state.digest("source.txt") + ".json")
        collision.write_text("user settings")
        candidate = self.prepare()
        self.assertEqual("user settings", collision.read_text())
        self.assertEqual("user settings", (Path(candidate["baseline_dir"]) / collision.relative_to(self.repo)).read_text())
        self.assertEqual("before\n", self.source.read_text())
        self.assertTrue(Path(candidate["inventory_path"]).is_file())

    def test_ship_state_can_be_an_ordinary_file(self):
        source = self.repo / ".ship-state"
        source.write_text("user data")
        candidate = self.prepare()
        self.assertEqual("user data", (Path(candidate["baseline_dir"]) / ".ship-state").read_text())

    def test_inventory_rejects_a_foreign_or_git_repository(self):
        foreign = self.root / "foreign"
        foreign.mkdir()
        with self.assertRaisesRegex(ValueError, "another repository"):
            inventory.capture(foreign, self.run, self.c, "api", workflow=workflow)
        (self.repo / ".git").mkdir()
        with self.assertRaisesRegex(ValueError, "Git repository"):
            self.snapshot()

    def test_active_run_inside_repository_is_not_observed(self):
        inside = self.repo / "runs" / "current"
        inside.mkdir(parents=True)
        (inside / "state.json").write_text("state")
        snapshot = inventory.capture(self.repo, inside, self.c, "api", workflow=workflow)
        self.assertNotIn("runs/current/state.json", snapshot["files"])

    def test_reserved_workflow_histories_are_not_treated_as_source(self):
        plans = self.repo / "plans"
        run = plans / ".ship-runs/current"
        other = plans / ".fix-runs/other"
        bootstrap = plans / ".bootstrap-operations/example"
        proposal = plans / ".proposal-operations/example"
        for folder in (run, other, bootstrap, proposal):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "state.json").write_text("workflow state")
        (plans / "approved.md").write_text("user plan")
        snapshot = inventory.capture(self.repo, run, self.c, "api", workflow=workflow)
        self.assertIn("plans/approved.md", snapshot["files"])
        self.assertFalse(any(name.startswith(("plans/.ship-runs/", "plans/.fix-runs/",
                                               "plans/.bootstrap-operations/", "plans/.proposal-operations/"))
                             for name in snapshot["files"]))
        scoped = workflow.state.capture(self.repo, ["plans/.fix-runs/other/state.json"])
        with self.assertRaisesRegex(ValueError, "Scoped source differs"):
            inventory.require_scoped_projection(snapshot, scoped, state=workflow.state)
        (other / "state.json").write_text("updated by another run")
        self.assertEqual(snapshot, inventory.capture(self.repo, run, self.c, "api", workflow=workflow))

    def test_reserved_workflow_path_symlink_is_still_observed(self):
        plans = self.repo / "plans"
        run = plans / ".ship-runs/current"
        run.mkdir(parents=True)
        (plans / ".fix-runs").symlink_to(self.repo / "somewhere", target_is_directory=True)
        snapshot = inventory.capture(self.repo, run, self.c, "api", workflow=workflow)
        self.assertEqual("symlink", snapshot["files"]["plans/.fix-runs"]["kind"])
