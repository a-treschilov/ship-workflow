"""Reservation arbitration decisions with mocked authorization and pending records."""

import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

from lifecycle_context import workflow

path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_reservation.py"
spec = importlib.util.spec_from_file_location("slice_repo_repair_reservation_unit", path)
reservation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reservation)


class SliceRepoRepairReservationUnitTests(unittest.TestCase):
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
