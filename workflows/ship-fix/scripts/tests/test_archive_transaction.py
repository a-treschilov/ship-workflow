"""Exercise safe archive transaction preparation with real temporary artifacts."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from lifecycle_context import workflow
import test_archive_preparation as fixtures


MODULE = Path(__file__).resolve().parents[2] / "lib/archive_transaction.py"
spec = importlib.util.spec_from_file_location("test_archive_transaction", MODULE)
transaction = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transaction)


class ArchiveTransactionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        fixture = self.fixture
        (fixture.run / "operations").mkdir()
        self.index = fixture.project / "README.md"
        self.index.write_text("[plan](plans/team/plan.md#part)\n")
        self.prepared = fixture.stage()
        self.staged = transaction.indexes.stage(fixture.project, fixture.contract, fixture.value,
            self.prepared["preparation_path"], workflow=workflow, journal=fixtures.journal)
        self.inventory_path = Path(self.staged["indexes_path"])
        self.inventory = json.loads(self.inventory_path.read_text())
        row = self.inventory["documents"][0]
        self.sha = lambda path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
        report = {"schema_version": 1, "inventory_sha256": self.sha(self.inventory_path),
                  "whole_inventory_inspected": True, "documents": [{"path": row["path"],
                    "before_sha256": row["before_sha256"], "decision": "update", "reason": "Referring index."}]}
        seals = {str(fixture.contract): self.sha(fixture.contract), self.prepared["preparation_path"]: self.sha(self.prepared["preparation_path"]),
                 str(self.inventory_path): self.sha(self.inventory_path), str(fixture.certificate): fixture.cert_hash,
                 row["baseline_path"]: row["baseline_sha256"], row["preview_path"]: row["preview_sha256"]}
        self.selection = fixture.run / "archive/selection.json"
        self.selection.write_text(json.dumps({"run_id": "run-1", "report": report,
            "result": transaction.selection.validate(report, self.inventory, self.sha(self.inventory_path)), "artifact_hashes": seals}))

    def prepare(self, *, eligible=lambda _path: True):
        fixture = self.fixture
        return transaction.prepare(fixture.project, fixture.contract, fixture.value, self.prepared["preparation_path"],
            self.inventory_path, self.selection, workflow=workflow, journal=fixtures.journal,
            verify_selection=lambda: None, eligible_path=eligible)

    def apply(self, prepared):
        fixture = self.fixture
        return transaction.apply_prepared(fixture.project, fixture.contract, fixture.value, prepared["transaction_path"],
            workflow=workflow, journal=fixtures.journal, verify_proofs=lambda _intent: None, eligible_path=lambda _path: True)

    def test_exclusive_rename_never_overwrites_an_existing_file(self):
        directory = self.fixture.project / "rename-test"
        directory.mkdir()
        (directory / "source").write_text("source")
        (directory / "target").write_text("user target")
        with workflow.state.open_directory(directory) as fd:
            with self.assertRaises(FileExistsError):
                transaction.exclusive_rename(fd, "source", fd, "target")
            self.assertEqual("user target", (directory / "target").read_text())
            self.assertEqual("source", (directory / "source").read_text())
            (directory / "target").unlink()
            transaction.exclusive_rename(fd, "source", fd, "target")
        self.assertEqual("source", (directory / "target").read_text())

    def finalize(self):
        fixture = self.fixture
        return transaction.finalize(fixture.project, fixture.contract, fixture.value, workflow=workflow,
                                    journal=fixtures.journal, verify_proofs=lambda _intent: None,
                                    eligible_path=lambda _path: True)

    def test_prepares_idempotently_without_changing_live_documents(self):
        result = self.prepare()
        self.assertEqual(result, self.prepare())
        intent = json.loads(Path(result["transaction_path"]).read_text())
        self.assertEqual([str(self.index)], [row["path"] for row in intent["updates"]])
        self.assertEqual("[plan](plans/team/plan.md#part)\n", self.index.read_text())
        self.assertTrue(self.fixture.source.exists())
        self.assertFalse(self.fixture.destination.exists())

    def test_unavailable_atomic_rename_is_rejected_before_publication(self):
        prepared = self.prepare()
        with patch.object(transaction, "atomic_rename_function", side_effect=OSError("unavailable")), self.assertRaises(OSError):
            self.apply(prepared)
        self.assertFalse(self.fixture.destination.exists())
        self.assertFalse((self.fixture.run / "archive/active-transaction.json").exists())
        self.assertEqual("[plan](plans/team/plan.md#part)\n", self.index.read_text())

    def test_refuses_stale_or_certification_unsafe_index(self):
        with self.assertRaisesRegex(ValueError, "invalidate certified source"):
            self.prepare(eligible=lambda path: Path(path) != self.fixture.destination)
        with self.assertRaisesRegex(ValueError, "certification-safe"):
            self.prepare(eligible=lambda path: Path(path) != self.index)
        self.index.write_text("user changed this index\n")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.prepare()
        self.assertEqual([], list((self.fixture.run / "archive").glob("transaction-*.json")))

    def test_publishes_reviewed_preview_and_index_but_keeps_live_plan(self):
        prepared = self.prepare()
        result = self.apply(prepared)
        self.assertTrue(self.fixture.source.exists())
        self.assertEqual(Path(self.prepared["preview_path"]).read_bytes(), self.fixture.destination.read_bytes())
        self.assertEqual("[plan](plans/done/team/plan.md#part)\n", self.index.read_text())
        ready = json.loads(Path(result["ready_path"]).read_text())
        self.assertTrue(os.path.samefile(ready["temporary_path"], self.fixture.destination))
        self.assertEqual(result, self.apply(prepared))

    def test_reconciles_interruption_after_an_index_write(self):
        prepared = self.prepare()
        replace = transaction.replace_index
        def interrupted(*args, **kwargs):
            replace(*args, **kwargs)
            raise OSError("simulated interruption")
        with patch.object(transaction, "replace_index", side_effect=interrupted), self.assertRaisesRegex(OSError, "interruption"):
            self.apply(prepared)
        self.assertTrue(self.fixture.source.exists())
        self.assertTrue(self.fixture.destination.exists())
        self.assertFalse((self.fixture.run / "archive/publication-ready.json").exists())
        result = self.apply(prepared)
        self.assertTrue(Path(result["ready_path"]).exists())
        self.assertEqual("[plan](plans/done/team/plan.md#part)\n", self.index.read_text())

    def test_recovers_interruption_immediately_after_atomic_index_swap(self):
        prepared = self.prepare()
        exchange = transaction.exchange_entries
        def interrupted(*args):
            exchange(*args)
            raise OSError("simulated interruption")
        with patch.object(transaction, "exchange_entries", side_effect=interrupted), self.assertRaises(OSError):
            self.apply(prepared)
        self.assertEqual("[plan](plans/done/team/plan.md#part)\n", self.index.read_text())
        self.assertTrue(self.fixture.source.exists())
        self.assertTrue(Path(self.apply(prepared)["ready_path"]).is_file())

    def test_retries_a_missing_or_replaced_index_temporary_without_overwriting_it(self):
        prepared = self.prepare()
        with patch.object(transaction, "exchange_entries", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.apply(prepared)
        old_marker = next((self.fixture.run / "archive").glob("index-swap-*.json"))
        marker_bytes = old_marker.read_bytes()
        old_temp = Path(json.loads(marker_bytes)["temporary_path"])
        old_temp.unlink()
        old_temp.write_text("user replacement")
        result = self.apply(prepared)
        self.assertTrue(Path(result["ready_path"]).exists())
        self.assertEqual("user replacement", old_temp.read_text())
        self.assertEqual(marker_bytes, old_marker.read_bytes())
        self.assertEqual(2, len(list((self.fixture.run / "archive").glob("index-swap-*.json"))))

    def test_resumes_an_existing_unversioned_index_swap_marker(self):
        prepared = self.prepare()
        with patch.object(transaction, "exchange_entries", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.apply(prepared)
        marker = next((self.fixture.run / "archive").glob("index-swap-*.json"))
        legacy, _ = transaction.index_swap.marker_names(self.fixture.run, prepared["transaction_sha256"], str(self.index))
        marker.rename(legacy)
        result = self.apply(prepared)
        self.assertTrue(Path(result["ready_path"]).exists())
        self.assertEqual("[plan](plans/done/team/plan.md#part)\n", self.index.read_text())

    def test_recovers_interruption_after_preserving_old_index(self):
        prepared = self.prepare()
        publish = fixtures.journal.publish
        def interrupted(path, *args, **kwargs):
            if Path(path).name.startswith("index-done-"):
                raise OSError("simulated interruption")
            return publish(path, *args, **kwargs)
        with patch.object(fixtures.journal, "publish", side_effect=interrupted), self.assertRaises(OSError):
            self.apply(prepared)
        originals = list((self.fixture.run / "archive").glob("index-original-*.bin"))
        self.assertEqual(1, len(originals))
        self.assertEqual("[plan](plans/team/plan.md#part)\n", originals[0].read_text())
        self.assertTrue(Path(self.apply(prepared)["ready_path"]).is_file())

    def test_index_backup_collision_never_overwrites_an_existing_file(self):
        prepared = self.prepare()
        rename = transaction.exclusive_rename
        collision = []
        def with_collision(source_dir, source, target_dir, target):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=target_dir)
            with os.fdopen(fd, "w") as handle:
                handle.write("user backup")
            collision.append(self.fixture.run / "archive" / target)
            return rename(source_dir, source, target_dir, target)
        with patch.object(transaction, "exclusive_rename", side_effect=with_collision):
            result = self.apply(prepared)
        self.assertEqual("user backup", collision[0].read_text())
        self.assertTrue(Path(result["ready_path"]).is_file())

    def test_never_overwrites_a_new_destination_or_unrelated_index_edit(self):
        prepared = self.prepare()
        self.fixture.destination.parent.mkdir(parents=True)
        self.fixture.destination.write_text("user file")
        with self.assertRaisesRegex(ValueError, "destination already exists"):
            self.apply(prepared)
        self.assertEqual("user file", self.fixture.destination.read_text())
        self.fixture.destination.unlink()
        self.index.write_text("user edits\n")
        with self.assertRaisesRegex(ValueError, "index changed"):
            self.apply(prepared)
        self.assertEqual("user edits\n", self.index.read_text())
        self.assertTrue(self.fixture.source.exists())

    def test_tampered_transaction_cannot_authorize_another_file(self):
        prepared = self.prepare()
        path = Path(prepared["transaction_path"])
        intent = json.loads(path.read_text())
        intent["updates"][0]["path"] = str(self.fixture.project / "other.md")
        path.write_text(json.dumps(intent))
        with self.assertRaisesRegex(ValueError, "does not bind"):
            self.apply(prepared)
        self.assertFalse(self.fixture.destination.exists())
        self.assertEqual("[plan](plans/team/plan.md#part)\n", self.index.read_text())

    def test_recovers_an_interrupted_destination_copy(self):
        prepared = self.prepare()
        copy = transaction.copy_checked
        def interrupted(source, target, expected, **kwargs):
            if Path(source) == Path(self.prepared["preview_path"]):
                target.write(b"incomplete")
                raise OSError("simulated interruption")
            return copy(source, target, expected, **kwargs)
        with patch.object(transaction, "copy_checked", side_effect=interrupted), self.assertRaises(OSError):
            self.apply(prepared)
        owners = list((self.fixture.run / "archive").glob("temp-owner-*.json"))
        self.assertEqual(1, len(owners))
        temporary = Path(json.loads(owners[0].read_text())["temporary_path"])
        self.assertEqual(b"incomplete", temporary.read_bytes())
        result = self.apply(prepared)
        self.assertTrue(Path(result["ready_path"]).exists())
        self.assertEqual(b"incomplete", temporary.read_bytes())
        self.assertEqual(Path(self.prepared["preview_path"]).read_bytes(), self.fixture.destination.read_bytes())

    def test_recovers_when_owned_temporary_link_disappears_after_publication(self):
        prepared = self.prepare()
        with patch.object(transaction, "replace_index", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.apply(prepared)
        owner = next((self.fixture.run / "archive").glob("temp-owner-*.json"))
        temporary = Path(json.loads(owner.read_text())["temporary_path"])
        temporary.unlink()
        result = self.apply(prepared)
        self.assertTrue(Path(result["ready_path"]).exists())
        self.assertTrue(os.path.samefile(temporary, self.fixture.destination))

    def test_unowned_temporary_collision_is_never_overwritten(self):
        prepared = self.prepare()
        self.fixture.destination.parent.mkdir(parents=True)
        nonce = "f" * 32
        foreign = self.fixture.run / "archive" / (".ship-archive-" + nonce + ".tmp")
        foreign.write_text("user data")
        attempts = iter((nonce, "e" * 32))
        def candidate(parent, prefix, _eligible):
            value = next(attempts) if prefix == "ship-archive-" else "d" * 32
            return parent / ("." + prefix + value + ".tmp"), value
        with patch.object(transaction, "temporary_candidate", side_effect=candidate):
            result = self.apply(prepared)
        self.assertEqual("user data", foreign.read_text())
        self.assertTrue(Path(result["ready_path"]).exists())

    def test_witness_outside_run_is_retained_when_run_paths_are_ineligible(self):
        prepared = self.prepare()
        fixture = self.fixture
        def eligible(path):
            path = Path(path)
            return path.parent != fixture.run / "archive"
        result = transaction.apply_prepared(fixture.project, fixture.contract, fixture.value, prepared["transaction_path"],
            workflow=workflow, journal=fixtures.journal, verify_proofs=lambda _intent: None, eligible_path=eligible)
        witness = Path(json.loads(Path(result["ready_path"]).read_text())["temporary_path"])
        self.assertEqual(fixture.destination.parent, witness.parent)
        self.assertEqual("archived", self.finalize()["archive_status"])
        self.assertTrue(os.path.samefile(witness, fixture.destination))

    def test_replaced_temporary_is_not_deleted_when_owner_record_fails(self):
        prepared = self.prepare()
        publish = fixtures.journal.publish
        replacement = []
        def interrupted(path, record, **kwargs):
            if Path(path).name.startswith("temp-owner-"):
                temporary = Path(record["temporary_path"])
                temporary.unlink()
                temporary.write_text("user replacement")
                replacement.append(temporary)
                raise OSError("simulated owner record failure")
            return publish(path, record, **kwargs)
        with patch.object(fixtures.journal, "publish", side_effect=interrupted), self.assertRaises(OSError):
            self.apply(prepared)
        self.assertEqual("user replacement", replacement[0].read_text())
        self.assertTrue(self.fixture.source.exists())
        self.assertFalse(self.fixture.destination.exists())

    def test_temporary_names_avoid_certified_input_patterns(self):
        prepared = self.prepare()
        fixture = self.fixture
        result = transaction.apply_prepared(fixture.project, fixture.contract, fixture.value, prepared["transaction_path"],
            workflow=workflow, journal=fixtures.journal, verify_proofs=lambda _intent: None,
            eligible_path=lambda path: not str(path).endswith(".tmp"))
        ready = json.loads(Path(result["ready_path"]).read_text())
        self.assertFalse(ready["temporary_path"].endswith(".tmp"))

    def test_temporary_names_can_avoid_workflow_named_inputs(self):
        prepared = self.prepare()
        fixture = self.fixture
        result = transaction.apply_prepared(fixture.project, fixture.contract, fixture.value, prepared["transaction_path"],
            workflow=workflow, journal=fixtures.journal, verify_proofs=lambda _intent: None,
            eligible_path=lambda path: "ship-" not in Path(path).name)
        ready = json.loads(Path(result["ready_path"]).read_text())
        self.assertNotIn("ship-", Path(ready["temporary_path"]).name)

    def test_ineligible_old_temporary_is_not_probed_or_removed(self):
        prepared = self.prepare()
        copy = transaction.copy_checked
        def interrupted(source, target, expected, **kwargs):
            if Path(source) == Path(self.prepared["preview_path"]):
                target.write(b"partial")
                raise OSError("interrupted")
            return copy(source, target, expected, **kwargs)
        with patch.object(transaction, "copy_checked", side_effect=interrupted), self.assertRaises(OSError):
            self.apply(prepared)
        owner = next((self.fixture.run / "archive").glob("temp-owner-*.json"))
        old_temp = Path(json.loads(owner.read_text())["temporary_path"])
        stat_at = transaction.stat_at
        def guarded_stat(directory, name):
            if name == old_temp.name:
                raise AssertionError("ineligible temporary was probed")
            return stat_at(directory, name)
        with patch.object(transaction, "stat_at", side_effect=guarded_stat):
            result = transaction.apply_prepared(self.fixture.project, self.fixture.contract, self.fixture.value,
                prepared["transaction_path"], workflow=workflow, journal=fixtures.journal,
                verify_proofs=lambda _intent: None, eligible_path=lambda path: Path(path) != old_temp)
        self.assertTrue(Path(result["ready_path"]).exists())
        self.assertEqual(b"partial", old_temp.read_bytes())

    def test_recovers_legacy_ready_transaction_without_removing_its_temporary(self):
        prepared = self.prepare()
        result = self.apply(prepared)
        ready_path = Path(result["ready_path"])
        ready = json.loads(ready_path.read_text())
        temporary = Path(ready["temporary_path"])
        legacy = self.fixture.destination.parent / (".ship-archive-" + prepared["transaction_sha256"][:32] + ".tmp")
        temporary.rename(legacy)
        ready["temporary_path"] = str(legacy)
        ready.pop("temporary_owner_path")
        ready.pop("temporary_owner_sha256")
        ready_path.write_text(json.dumps(ready))
        self.assertEqual("archived", self.finalize()["archive_status"])
        self.assertTrue(legacy.exists())

    def test_concurrent_index_edit_during_copy_is_preserved(self):
        prepared = self.prepare()
        copy = transaction.copy_checked
        def concurrent(source, target, expected, **kwargs):
            copy(source, target, expected, **kwargs)
            if Path(source).parent.name == "index-previews":
                self.index.write_text("concurrent edit\n")
        with patch.object(transaction, "copy_checked", side_effect=concurrent), \
             self.assertRaisesRegex(ValueError, "changed before its atomic swap"):
            self.apply(prepared)
        self.assertEqual("concurrent edit\n", self.index.read_text())
        self.assertTrue(self.fixture.source.exists())

    def test_concurrent_index_replacement_during_swap_is_restored(self):
        prepared = self.prepare()
        exchange = transaction.exchange_entries
        replaced = [False]
        def concurrent(first_dir, first, second_dir, second):
            if not replaced[0]:
                replaced[0] = True
                os.rename(first, "original-preserved.md", src_dir_fd=first_dir, dst_dir_fd=first_dir)
                fd = os.open(first, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=first_dir)
                with os.fdopen(fd, "w") as handle:
                    handle.write("concurrent user work")
            return exchange(first_dir, first, second_dir, second)
        with patch.object(transaction, "exchange_entries", side_effect=concurrent), \
             self.assertRaisesRegex(ValueError, "changed during its atomic swap"):
            self.apply(prepared)
        self.assertEqual("concurrent user work", self.index.read_text())
        self.assertEqual("[plan](plans/team/plan.md#part)\n", (self.fixture.project / "original-preserved.md").read_text())

    def test_concurrent_edit_after_swap_preserves_original_and_new_versions(self):
        prepared = self.prepare()
        exchange = transaction.exchange_entries
        def concurrent(first_dir, first, second_dir, second):
            exchange(first_dir, first, second_dir, second)
            self.index.write_text("new user version")
        with patch.object(transaction, "exchange_entries", side_effect=concurrent), \
             self.assertRaisesRegex(ValueError, "changed during its atomic swap"):
            self.apply(prepared)
        self.assertEqual("new user version", self.index.read_text())
        saved = list(self.fixture.project.glob(".ship-index-*.tmp"))
        self.assertEqual(1, len(saved))
        self.assertEqual("[plan](plans/team/plan.md#part)\n", saved[0].read_text())

    def test_finalizes_idempotently_without_deleting_a_recreated_plan(self):
        prepared = self.prepare()
        ready = self.apply(prepared)
        result = self.finalize()
        self.assertEqual("archived", result["archive_status"])
        self.assertFalse(self.fixture.source.exists())
        self.assertTrue(self.fixture.destination.exists())
        temporary = json.loads(Path(ready["ready_path"]).read_text())["temporary_path"]
        self.assertTrue(Path(temporary).exists())
        self.assertEqual(self.fixture.run / "archive", Path(temporary).parent)
        self.assertEqual(result, self.finalize())
        self.fixture.source.write_text(self.fixture.plan)
        with self.assertRaisesRegex(ValueError, "appeared at the original path"):
            self.finalize()
        self.assertEqual(self.fixture.plan, self.fixture.source.read_text())

    def test_finalized_history_survives_later_index_edits_but_checks_original_backup(self):
        prepared = self.prepare()
        self.apply(prepared)
        self.finalize()
        self.index.write_text("A later, unrelated index update.\n")
        fixture = self.fixture
        transaction.verify_ready(fixture.project, fixture.contract, fixture.value, workflow=workflow,
                                 journal=fixtures.journal, verify_proofs=lambda _intent: None)
        self.assertEqual("archived", self.finalize()["archive_status"])
        self.index.unlink()
        transaction.verify_ready(fixture.project, fixture.contract, fixture.value, workflow=workflow,
                                 journal=fixtures.journal, verify_proofs=lambda _intent: None)
        final_path = fixture.run / "archive/publication.json"
        final_bytes = final_path.read_bytes()
        final_path.write_text("{}")
        with self.assertRaises(ValueError):
            transaction.verify_ready(fixture.project, fixture.contract, fixture.value, workflow=workflow,
                                     journal=fixtures.journal, verify_proofs=lambda _intent: None)
        final_path.write_bytes(final_bytes)
        done = next((fixture.run / "archive").glob("index-done-*.json"))
        backup = Path(json.loads(done.read_text())["backup_path"])
        backup.write_text("tampered original")
        with self.assertRaises(ValueError):
            transaction.verify_ready(fixture.project, fixture.contract, fixture.value, workflow=workflow,
                                     journal=fixtures.journal, verify_proofs=lambda _intent: None)

    def test_index_edits_before_final_receipt_still_block_removal(self):
        prepared = self.prepare()
        self.apply(prepared)
        self.index.write_text("Concurrent user edit.\n")
        with self.assertRaisesRegex(ValueError, "index changed"):
            self.finalize()
        self.assertTrue(self.fixture.source.exists())
        self.assertEqual("Concurrent user edit.\n", self.index.read_text())

    def test_recovers_interruption_after_source_removal(self):
        prepared = self.prepare()
        self.apply(prepared)
        publish = fixtures.journal.publish
        def interrupted(path, *args, **kwargs):
            if Path(path).name == "publication.json":
                raise OSError("simulated interruption")
            return publish(path, *args, **kwargs)
        with patch.object(fixtures.journal, "publish", side_effect=interrupted), \
             self.assertRaisesRegex(OSError, "interruption"):
            self.finalize()
        self.assertFalse(self.fixture.source.exists())
        self.assertTrue(self.fixture.destination.exists())
        self.assertEqual("archived", self.finalize()["archive_status"])

    def test_preserves_a_recreated_plan_after_interrupted_removal(self):
        prepared = self.prepare()
        self.apply(prepared)
        publish = fixtures.journal.publish
        def interrupted(path, *args, **kwargs):
            if Path(path).name == "publication.json":
                raise OSError("simulated interruption")
            return publish(path, *args, **kwargs)
        with patch.object(fixtures.journal, "publish", side_effect=interrupted), self.assertRaises(OSError):
            self.finalize()
        self.fixture.source.write_text(self.fixture.plan)
        with self.assertRaisesRegex(ValueError, "inputs changed"):
            self.finalize()
        self.assertEqual(self.fixture.plan, self.fixture.source.read_text())

    def test_concurrent_replacement_at_source_move_is_restored_without_overwrite(self):
        prepared = self.prepare()
        self.apply(prepared)
        rename = transaction.exclusive_rename
        replaced = [False]
        def concurrent(source_directory, source, target_directory, target):
            if source == self.fixture.source.name and not replaced[0]:
                replaced[0] = True
                os.rename(source, "original-preserved.md", src_dir_fd=source_directory, dst_dir_fd=source_directory)
                fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=source_directory)
                with os.fdopen(fd, "w") as handle:
                    handle.write("concurrent user work")
            return rename(source_directory, source, target_directory, target)
        with patch.object(transaction, "exclusive_rename", side_effect=concurrent), \
             self.assertRaisesRegex(ValueError, "changed during archival"):
            self.finalize()
        self.assertEqual("concurrent user work", self.fixture.source.read_text())
        self.assertEqual(self.fixture.plan, (self.fixture.source.parent / "original-preserved.md").read_text())
        self.assertFalse((self.fixture.run / "archive/publication.json").exists())

    def test_two_concurrent_source_versions_are_both_preserved(self):
        prepared = self.prepare()
        self.apply(prepared)
        rename = transaction.exclusive_rename
        replaced = [False]
        def concurrent(source_directory, source, target_directory, target):
            if source == self.fixture.source.name and not replaced[0]:
                replaced[0] = True
                os.rename(source, "original-preserved.md", src_dir_fd=source_directory, dst_dir_fd=source_directory)
                fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=source_directory)
                with os.fdopen(fd, "w") as handle:
                    handle.write("first user version")
                rename(source_directory, source, target_directory, target)
                fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=source_directory)
                with os.fdopen(fd, "w") as handle:
                    handle.write("second user version")
                return
            return rename(source_directory, source, target_directory, target)
        with patch.object(transaction, "exclusive_rename", side_effect=concurrent), \
             self.assertRaisesRegex(ValueError, "changed during archival"):
            self.finalize()
        marker = next((self.fixture.run / "archive").glob("source-move-*.json"))
        backup = Path(json.loads(marker.read_text())["backup_path"])
        self.assertEqual("first user version", backup.read_text())
        self.assertEqual("second user version", self.fixture.source.read_text())


if __name__ == "__main__":
    unittest.main()
