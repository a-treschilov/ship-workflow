"""Exercise guarded discovery and staging of plan references."""

import importlib.util
import json
import errno
import codecs
from pathlib import Path
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from lifecycle_context import workflow
import test_archive_preparation as fixtures


MODULE = Path(__file__).resolve().parents[2] / "lib/archive_indexes.py"
spec = importlib.util.spec_from_file_location("test_archive_indexes", MODULE)
indexes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(indexes)
spec = importlib.util.spec_from_file_location("test_autonomous_index_review", MODULE.with_name("autonomous_index_review.py"))
index_review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(index_review)


class ArchiveIndexTests(unittest.TestCase):
    def test_bom_marked_unicode_indexes_keep_encoding_and_byte_order(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        encodings = [("utf-8", codecs.BOM_UTF8), ("utf-16-le", codecs.BOM_UTF16_LE),
                     ("utf-16-be", codecs.BOM_UTF16_BE), ("utf-32-le", codecs.BOM_UTF32_LE),
                     ("utf-32-be", codecs.BOM_UTF32_BE)]
        before = "[plan](plans/team/plan.md#section)\n"
        after = "[plan](plans/done/team/plan.md#section)\n"
        for encoding, bom in encodings:
            (fixture.project / (encoding + ".md")).write_bytes(bom + before.encode(encoding))
        prepared = fixture.stage()
        result = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                               workflow=workflow, journal=fixtures.journal)
        rows = {Path(row["path"]).name: row for row in json.loads(Path(result["indexes_path"]).read_text())["documents"]}
        self.assertEqual(len(encodings), result["index_candidates"])
        self.assertEqual([], result["unresolved_indexes"])
        for encoding, bom in encodings:
            row = rows[encoding + ".md"]
            self.assertEqual(encoding, row["encoding"])
            self.assertEqual(bom + after.encode(encoding), Path(row["preview_path"]).read_bytes())
            self.assertEqual(bom + before.encode(encoding), (fixture.project / (encoding + ".md")).read_bytes())

    def test_deadline_and_large_document_are_not_silently_skipped(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            source = project / "plan.md"
            source.write_text("approved")
            (project / "large.md").write_text("[plan](plan.md)\n")
            (project / "unrelated.md").write_text("unrelated content\n")
            value = {"repo_paths": {}, "read_excludes": {}}
            with patch.object(indexes, "_MAX_PREVIEW_BYTES", 1):
                result = indexes.discover(project, value, source, project / "done/plan.md", workflow=workflow)
            self.assertEqual("large.md", Path(result[0]["path"]).name)
            self.assertTrue(result[0]["streamed"])
            self.assertEqual(1, len(result))
            with self.assertRaises(TimeoutError):
                indexes.discover(project, value, source, project / "done/plan.md", workflow=workflow,
                                 deadline=datetime.now(timezone.utc) - timedelta(seconds=1))

    def test_large_bom_marked_indexes_are_streamed_without_changing_originals(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        index = fixture.project / "large.md"
        before = "# Index\r\n[plan](plans/team/plan.md#part)\r\n" + "line\r\n" * 100
        after = "# Index\r\n[plan](plans/done/team/plan.md#part)\r\n" + "line\r\n" * 100
        index.write_bytes(codecs.BOM_UTF16_LE + before.encode("utf-16-le"))
        prepared = fixture.stage()
        with patch.object(indexes, "_MAX_PREVIEW_BYTES", 1):
            result = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                                   workflow=workflow, journal=fixtures.journal)
        self.assertEqual([], result["unresolved_indexes"])
        row = json.loads(Path(result["indexes_path"]).read_text())["documents"][0]
        self.assertEqual("utf-16-le", row["encoding"])
        self.assertEqual(codecs.BOM_UTF16_LE + after.encode("utf-16-le"), Path(row["preview_path"]).read_bytes())
        self.assertEqual(codecs.BOM_UTF16_LE + before.encode("utf-16-le"), index.read_bytes())
        self.assertFalse(list((fixture.run / "archive/index-previews").glob(".archive-index-*.tmp")))

    def test_long_line_is_reported_without_publishing_a_partial_preview(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        index = fixture.project / "long.md"
        index.write_text("x" * 200 + " [plan](plans/team/plan.md)\n")
        prepared = fixture.stage()
        with patch.object(indexes, "_MAX_PREVIEW_BYTES", 1), patch.object(indexes, "_MAX_LINE_CHARS", 64):
            result = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                                   workflow=workflow, journal=fixtures.journal)
        self.assertEqual([str(index)], result["unresolved_indexes"])
        row = json.loads(Path(result["indexes_path"]).read_text())["documents"][0]
        self.assertIn("long-line", row["unresolved"])
        self.assertNotIn("preview_path", row)

    def test_discovers_references_without_reading_excluded_or_run_history(self):
        with tempfile.TemporaryDirectory() as temp:
            project = Path(temp).resolve()
            source = project / "plans/plan.md"
            source.parent.mkdir()
            source.write_text("approved plan")
            destination = project / "plans/done/plan.md"
            (project / "README.md").write_text("[plan](plans/plan.md#section)\n")
            (project / "encoded.md").write_text("[plan](plans/%70lan.md)\n")
            (project / "other.md").write_text("Nothing references this document.\n")
            (project / "binary.md").write_bytes(b"not utf8: \xff")
            (project / "ambiguous.md").write_text('<a href=plans/plan.md>plan</a>')
            (project / "snippet.md").write_text("A code sample: `plan.md`\n")
            private = project / "private"
            private.mkdir()
            (private / "secret.md").write_text("[private](../plans/plan.md)")
            (project / ".agents").mkdir()
            (project / ".agents/history.md").write_text("[internal](../plans/plan.md)")
            (project / "alias").symlink_to(private, target_is_directory=True)
            value = {"repo_paths": {"app": str(project)}, "read_excludes": {"app": ["private"]}}
            original = workflow.state.capture_open
            original_directory = workflow.state.open_directory

            def guarded_open(path, *args, **kwargs):
                self.assertFalse(Path(path).is_relative_to(private), "excluded file was opened")
                return original(path, *args, **kwargs)

            def guarded_directory(path, *args, **kwargs):
                self.assertFalse(Path(path).is_relative_to(private), "excluded directory was opened")
                return original_directory(path, *args, **kwargs)

            with patch.object(workflow.state, "capture_open", side_effect=guarded_open), \
                 patch.object(workflow.state, "open_directory", side_effect=guarded_directory):
                found = indexes.discover(project, value, source, destination, workflow=workflow)
            by_name = {Path(row["path"]).name: row for row in found}
            self.assertEqual({"README.md", "encoded.md", "binary.md", "ambiguous.md", "snippet.md"}, set(by_name))
            self.assertEqual("[plan](plans/done/plan.md#section)\n", by_name["README.md"]["after"])
            self.assertEqual("[plan](plans/done/plan.md)\n", by_name["encoded.md"]["after"])
            self.assertIn("encoding", by_name["binary.md"]["unresolved"])
            self.assertIn("Unquoted", by_name["ambiguous.md"]["unresolved"])
            self.assertIn("semantic inspection", by_name["snippet.md"]["unresolved"])

    def test_stages_immutable_previews_and_reconciles_new_references(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        first = fixture.project / "README.md"
        first.write_text("[plan](plans/team/plan.md#part)\n")
        prepared = fixture.stage()
        result = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                               workflow=workflow, journal=fixtures.journal)
        manifest_path = Path(result["indexes_path"])
        original_manifest = manifest_path.read_bytes()
        manifest = json.loads(original_manifest)
        self.assertEqual(1, result["index_candidates"])
        self.assertEqual("[plan](plans/team/plan.md#part)\n", first.read_text())
        self.assertEqual("[plan](plans/done/team/plan.md#part)\n", Path(manifest["documents"][0]["preview_path"]).read_text())
        self.assertEqual(first.read_bytes(), Path(manifest["documents"][0]["baseline_path"]).read_bytes())
        seals = index_review.inventory_paths(manifest, fixture.contract, fixture.value)
        baseline = Path(manifest["documents"][0]["baseline_path"])
        self.assertIn(str(baseline), seals)
        baseline_bytes = baseline.read_bytes()
        baseline.write_text("tampered")
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            index_review.inventory_paths(manifest, fixture.contract, fixture.value)
        baseline.write_bytes(baseline_bytes)
        self.assertEqual(result, indexes.stage(fixture.project, fixture.contract, fixture.value,
                                               prepared["preparation_path"], workflow=workflow, journal=fixtures.journal))
        transform = indexes.links.retarget
        def revised(*args):
            text, count = transform(*args)
            return (text + "\n" if count else text), count
        with patch.object(indexes.links, "retarget", side_effect=revised):
            revised_result = indexes.stage(fixture.project, fixture.contract, fixture.value,
                                           prepared["preparation_path"], workflow=workflow, journal=fixtures.journal)
        revised_manifest = json.loads(Path(revised_result["indexes_path"]).read_text())
        self.assertNotEqual(manifest["documents"][0]["preview_path"], revised_manifest["documents"][0]["preview_path"])
        self.assertEqual(original_manifest, manifest_path.read_bytes())
        original_discover = indexes.discover
        attempts = 0
        def transient(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise FileNotFoundError(errno.ENOENT, "entry was replaced during scan")
            return original_discover(*args, **kwargs)
        with patch.object(indexes, "discover", side_effect=transient):
            self.assertEqual(result, indexes.stage(fixture.project, fixture.contract, fixture.value,
                                                   prepared["preparation_path"], workflow=workflow, journal=fixtures.journal))
        self.assertEqual(2, attempts)
        second = fixture.project / "plans/index.md"
        second.write_text("[plan](team/plan.md)\n")
        later = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                              workflow=workflow, journal=fixtures.journal)
        self.assertEqual(2, later["index_candidates"])
        self.assertNotEqual(result["indexes_path"], later["indexes_path"])
        self.assertEqual(original_manifest, manifest_path.read_bytes())
        self.assertEqual("[plan](team/plan.md)\n", second.read_text())
        fixture.source.unlink()
        fixture.source.symlink_to(fixture.snapshot)
        with self.assertRaises((ValueError, OSError)):
            indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                          workflow=workflow, journal=fixtures.journal)

    def test_existing_unversioned_preparation_remains_readable(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        (fixture.project / "README.md").write_text("[plan](plans/team/plan.md)\n")
        current = fixture.stage()
        record = json.loads(Path(current["preparation_path"]).read_text())
        legacy_preview = fixture.run / "archive/plan-preview.md"
        legacy_preview.write_bytes(Path(current["preview_path"]).read_bytes())
        record["preview_path"] = str(legacy_preview)
        record.pop("renderer", None)
        record.pop("renderer_sha256", None)
        legacy = fixture.run / "archive/preparation.json"
        legacy.write_text(json.dumps(record))
        result = indexes.stage(fixture.project, fixture.contract, fixture.value, legacy,
                               workflow=workflow, journal=fixtures.journal)
        self.assertEqual(1, result["index_candidates"])

    def test_empty_inventory_is_selected_without_dispatching_an_agent(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        fixture.value["autonomy"] = {"technical_retries": 3}
        fixture.contract.write_text(json.dumps(fixture.value))
        import hashlib
        fixture.record["artifact_hashes"][str(fixture.contract)] = hashlib.sha256(fixture.contract.read_bytes()).hexdigest()
        fixture.report.write_text(json.dumps(fixture.record))
        prepared = fixture.stage()
        inventory = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                                  workflow=workflow, journal=fixtures.journal)
        self.assertEqual(0, inventory["index_candidates"])
        with patch.object(index_review.phase, "start") as start:
            result = index_review.advance(fixture.project, fixture.contract, fixture.value, fixture.cert_hash,
                prepared["preparation_path"], inventory["indexes_path"], "codex", "/tmp/codex",
                refresh=lambda: inventory, verify_ready=lambda: None, verify_models=False)
        start.assert_not_called()
        self.assertEqual([], result["index_update_paths"])
        self.assertIsNone(json.loads(Path(result["selection_path"]).read_text())["phase_id"])

    def test_missing_earlier_index_review_attempt_cannot_reset_budget(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        operations = fixture.run / "operations"
        operations.mkdir()
        fixture.value["autonomy"] = {"technical_retries": 3}
        fixture.contract.write_text(json.dumps(fixture.value))
        import hashlib
        fixture.record["artifact_hashes"][str(fixture.contract)] = hashlib.sha256(fixture.contract.read_bytes()).hexdigest()
        fixture.report.write_text(json.dumps(fixture.record))
        (fixture.project / "README.md").write_text("[plan](plans/team/plan.md)\n")
        prepared = fixture.stage()
        inventory = indexes.stage(fixture.project, fixture.contract, fixture.value, prepared["preparation_path"],
                                  workflow=workflow, journal=fixtures.journal)
        base = "auto-index-review-" + fixture.cert_hash
        (operations / (base + "-retry-2-dispatch.json")).write_text("{}")
        for earlier_task_exists in (False, True):
            if earlier_task_exists:
                (operations / (base + "-task.json")).write_text("{}")
            with self.subTest(earlier_task_exists=earlier_task_exists), \
                 self.assertRaisesRegex(ValueError, "missing earlier attempt"):
                index_review.advance(fixture.project, fixture.contract, fixture.value, fixture.cert_hash,
                    prepared["preparation_path"], inventory["indexes_path"], "codex", "/tmp/codex",
                    refresh=lambda: inventory, verify_ready=lambda: None, verify_models=False)

    def test_running_index_checker_is_observed_without_rescanning(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.run / "operations").mkdir()
        fixture.value["autonomy"] = {"technical_retries": 3}
        with patch.object(index_review.phase, "artifact_exists", side_effect=lambda path: path.name.endswith("-task.json")), \
             patch.object(index_review.phase.agent_operation, "inspect", return_value={"status": "running"}) as inspect, \
             patch.object(indexes, "discover", side_effect=AssertionError("unexpected rescan")):
            result = index_review.active_operation(fixture.contract, fixture.value, fixture.cert_hash)
        self.assertEqual("running", result["status"])
        inspect.assert_called_once()

    def test_changed_baseline_is_not_published_under_the_old_hash(self):
        fixture = fixtures.ArchivePreparationTests("test_prepares_replayable_candidate_without_moving_source")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        index = fixture.project / "README.md"
        index.write_text("changed during preparation")
        expected = "f" * 64
        with self.assertRaisesRegex(ValueError, "changed while reading"):
            indexes.stage_baseline(index, expected, fixture.run, fixture.value, workflow=workflow, deadline=None)
        self.assertFalse((fixture.run / "archive/index-baselines" / (expected + ".bin")).exists())


if __name__ == "__main__":
    unittest.main()
