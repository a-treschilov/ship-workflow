"""Isolated workflow tests; set SHIP_TEST_TMPDIR to the session scratchpad."""

import copy
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch


from state_fixtures import SCRIPT, StateFixture, finding, state


class StateValidationTests(StateFixture, unittest.TestCase):
    def test_project_ignored_dependencies_preserves_source_and_rejects_drift(self):
        (self.repo / ".gitignore").write_text("vendor/\n")
        (self.repo / "vendor").mkdir()
        dependency = self.repo / "vendor" / "shared.js"
        dependency.write_text("original")
        initial = self.save("initial.json", state.capture(self.repo, ["vendor/shared.js"]))
        scope = self.save("dependencies.json", ["vendor/shared.js"])
        projected = state.project_ignored_dependencies(initial, scope)
        self.assertNotIn("vendor/shared.js", projected["files"])
        self.assertEqual(state.capture(self.repo, [])['fingerprint'], projected['fingerprint'])
        original_file_state = state.file_state
        calls = []

        def changing_file_state(path):
            result = original_file_state(path)
            calls.append(path)
            if len(calls) == 1:
                dependency.write_text("changed mid-scan")
            return result

        with patch.object(state, "file_state", side_effect=changing_file_state):
            with self.assertRaisesRegex(ValueError, "changed during projection"):
                state.project_ignored_dependencies(initial, scope)
        dependency.write_text("changed")
        with self.assertRaisesRegex(ValueError, "Dependency changed"):
            state.project_ignored_dependencies(initial, scope)
        tracked = self.save("tracked.json", ["source.txt"])
        with self.assertRaisesRegex(ValueError, "tracked source"):
            state.project_ignored_dependencies(initial, tracked)

    def test_evidence_output_does_not_invalidate_source(self):
        directory = self.repo / ".claude"
        directory.mkdir()
        (directory / "review-findings.json").write_text("{}")
        state.write_once(self.root / "evidence.json", {"status": "passed"})
        self.assertEqual(self.manifest, state.capture(self.repo, ["source.txt"]))

    def test_file_mode_changes_invalidate_state(self):
        self.source.chmod(0o755)
        self.assertNotEqual(self.manifest["fingerprint"], state.capture(self.repo, ["source.txt"])["fingerprint"])

    def test_duplicate_and_stale_findings_are_rejected(self):
        for review in (self.review([finding(), finding()]),
                       {**self.review(), "source_fingerprint": "old"}):
            with self.assertRaises(ValueError):
                state.findings(review, "api", 1, self.manifest)
        state.findings(self.review([]), "api", 1, self.manifest)

    def test_carry_forward_ids_and_new_maximum(self):
        previous = self.review([finding("api-8")])
        current = self.review([finding("api-8", "regressed"), finding("api-9")], 2)
        state.findings(current, "api", 2, self.manifest, [previous])
        for entry in (finding("api-8"), finding("api-2"), finding("api-10", "recurring")):
            with self.assertRaises(ValueError):
                state.findings(self.review([entry], 2), "api", 2, self.manifest, [previous])

    def test_incomplete_or_duplicate_applied_results_are_rejected(self):
        good = {"round": 1, "applied": [{"id": "api-1", "verified": "Relevant assertion passed"}],
                "failed": [], "skipped": []}
        state.applied(good, self.review())
        for result in ({**good, "applied": []},
                       {**good, "skipped": [{"id": "api-1", "reason": "duplicated"}]},
                       {**good, "round": 2}):
            with self.assertRaises(ValueError):
                state.applied(result, self.review())

    def test_evidence_binds_to_final_source(self):
        proof = self.evidence_record()
        state.evidence(proof, self.manifest)
        self.source.write_text("gate fix")
        with self.assertRaises(ValueError):
            state.evidence(proof, state.capture(self.repo, ["source.txt"]))

    def test_source_changing_check_and_missing_log_rejected(self):
        proof = self.evidence_record()
        self.source.write_text("gate generated source")
        changed = self.save("changed.json", state.capture(self.repo, ["source.txt"]))
        with self.assertRaises(ValueError):
            state.evidence({**proof, "after_manifest": str(changed)}, state.checked_manifest(changed))
        with self.assertRaises(ValueError):
            state.evidence({**proof, "artifact_paths": [str(self.root / "missing.log")]}, self.manifest)

    def test_failed_unverified_and_false_green_evidence(self):
        proof = self.evidence_record()
        state.evidence({**proof, "status": "failed", "exit_code": 1, "reason": "assertion failed"}, self.manifest)
        state.evidence({**proof, "status": "unverified", "exit_code": None, "reason": "no test environment"}, self.manifest)
        for changes in ({"exit_code": 1}, {"exit_code": True}, {"status": "unverified", "exit_code": 0}):
            with self.assertRaises(ValueError):
                state.evidence({**proof, **changes}, self.manifest)


if __name__ == "__main__":
    unittest.main()
