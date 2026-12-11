"""A repo-review pass is reserved once, before source changes."""

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_slice_recovery import SliceRecoveryTests, workflow


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_reservation.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_reservation", path)
reservation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reservation)


class SliceRepoRepairReservationTests(SliceRecoveryTests):
    def test_reservation_rejoins_when_another_caller_wins_during_authorization(self):
        existing = {"path": "/run/reservation.json", "sha256": "verified", "record": {}}
        with patch.object(reservation, "pending", side_effect=[None, existing]), \
             patch.object(reservation.authorization, "publish",
                          side_effect=ValueError("Repo review changed before autonomous authorization")):
            result = reservation.reserve("/run/contract.json", "api", workflow=workflow, journal=object())
        self.assertEqual({"status": "reserved", **existing}, result)

    def test_reservation_does_not_hide_changed_review_without_a_valid_reservation(self):
        with patch.object(reservation, "pending", return_value=None), \
             patch.object(reservation.authorization, "publish",
                          side_effect=ValueError("Repo review changed before autonomous authorization")):
            with self.assertRaisesRegex(ValueError, "Repo review changed"):
                reservation.reserve("/run/contract.json", "api", workflow=workflow, journal=object())

    def test_reservation_does_not_hide_unrelated_authorization_errors(self):
        with patch.object(reservation, "pending", return_value=None) as pending, \
             patch.object(reservation.authorization, "publish", side_effect=ValueError("Invalid authorization")):
            with self.assertRaisesRegex(ValueError, "Invalid authorization"):
                reservation.reserve("/run/contract.json", "api", workflow=workflow, journal=object())
        self.assertEqual(1, pending.call_count)

    def test_reservation_rejoins_a_concurrently_reserved_budget(self):
        existing = {"path": "/run/reservation.json", "sha256": "verified", "record": {}}
        with patch.object(reservation, "pending", side_effect=[None, existing]), \
             patch.object(reservation.authorization, "publish", return_value={
                 "status": "blocked", "reason": "Existing repository repair reservation needs recovery"}):
            result = reservation.reserve("/run/contract.json", "api", workflow=workflow, journal=object())
        self.assertEqual({"status": "reserved", **existing}, result)

    def test_reservation_never_reads_an_excluded_repo_path(self):
        secret = self.repo / "private"
        self.c["read_excludes"] = {"api": ["private"]}
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        secret.mkdir()
        (secret / "secret.txt").write_text("unreadable by policy\n")
        protected = (secret.absolute(), secret.resolve())
        real_lstat = Path.lstat

        def guarded_lstat(path):
            self.assertFalse(any(path.is_relative_to(item) for item in protected), "read of excluded source")
            return real_lstat(path)

        with patch.object(Path, "lstat", guarded_lstat):
            result = reservation.reserve(self.contract, "api", workflow=workflow,
                                         journal=workflow._load_internal("operation_journal"))
        self.assertEqual("reserved", result["status"])

    def test_concurrent_reservations_rejoin_and_preserve_budget_after_edits(self):
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        journal = workflow._load_internal("operation_journal")
        def reserve():
            return reservation.reserve(self.contract, "api", workflow=workflow, journal=journal)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: reserve(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual("reserved", results[0]["status"])
        self.assertEqual(0, results[0]["record"]["review_fix_count"])
        self.assertTrue(workflow.pending_slice_reservation_marker(self.contract, self.c, "api",
                                                                  workflow.history(self.run / "api")))
        with self.assertRaisesRegex(ValueError, "unsettled slice repair reservation"):
            workflow.GateFixLineage(self.c, "api").audit(self.contract, set())
        budget = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(1, budget["reserved_passes"])
        self.assertEqual(results[0]["record"]["remaining_before"] - 1, budget["remaining_passes"])
        summary = workflow.digest(self.contract, "api")
        self.assertEqual("ok", summary["status"], summary)
        self.assertEqual(1, summary["review_budget"]["reserved_passes"])
        with self.assertRaisesRegex(ValueError, "reserves this repository"):
            workflow.phase_from_flags(self.contract, str(self.run / "telemetry/competing-start.json"),
                                     phase_id="competing", phase="review-fix", event="phase-start", repo="api",
                                     action="review-fix")
        with self.assertRaisesRegex(ValueError, "reserves this repository"):
            self.move_slice("b", "blocked", ["b.txt"], reason="competing transition")
        with self.assertRaisesRegex(ValueError, "reserves this repository"):
            self.repo_move("blocked", reason="competing transition")
        task = self.save("competing-task.json", {"contract": self.contract, "repo": "api", "repo_path": str(self.repo),
            "baseline_dir": str(self.base), "touched": self.repo_scope, "write_scope": ["**"],
            "evidence_dir": str(self.run / "competing-evidence")})
        script = Path(__file__).resolve().parents[1] / "ship_artifacts.py"
        observed = subprocess.run([sys.executable, "-I", "-B", str(script), "--task", task, "begin-edit", "a.txt"],
                                  capture_output=True, text=True)
        self.assertNotEqual(0, observed.returncode)
        self.assertIn("reserves this repository", observed.stderr)
        self.assertEqual("a1\n", (self.repo / "a.txt").read_text())
        (self.repo / "a.txt").write_text("partial author work\n")
        self.assertEqual(results[0], reserve())
        path = Path(results[0]["path"])
        record = json.loads(path.read_text())
        record["remaining_before"] += 100
        path.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "reservation differs"):
            reservation.pending(self.contract, "api", workflow=workflow)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceRepoRepairReservationTests(name) for name in (
        "test_concurrent_reservations_rejoin_and_preserve_budget_after_edits",
        "test_reservation_never_reads_an_excluded_repo_path",
        "test_reservation_rejoins_when_another_caller_wins_during_authorization",
        "test_reservation_does_not_hide_changed_review_without_a_valid_reservation",
        "test_reservation_does_not_hide_unrelated_authorization_errors",
        "test_reservation_rejoins_a_concurrently_reserved_budget"))
