"""Bind automatic slice repo repair to the real, original user authorization."""

import copy
import importlib.util
import json
from pathlib import Path
import unittest

from test_slice_recovery import SliceRecoveryTests, workflow


path = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_authorization.py"
spec = importlib.util.spec_from_file_location("ship_test_slice_repo_repair_authorization", path)
authorization = importlib.util.module_from_spec(spec)
spec.loader.exec_module(authorization)


class SliceRepoRepairAuthorizationTests(SliceRecoveryTests):
    def test_binds_existing_user_authorization_and_replays_after_edits(self):
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        journal = workflow._load_internal("operation_journal")
        result = authorization.publish(self.contract, "api", workflow=workflow, journal=journal)
        self.assertEqual("ready", result["status"])
        record = result["record"]
        self.assertEqual(self.c["autonomy"]["user_authorization"], record["user_authorization"])
        self.assertEqual(self.c["autonomy"]["approved_at"], record["approved_at"])
        self.assertEqual({"a": ["a.txt"]}, record["edit_paths"])
        self.assertEqual(["b"], record["recertify_slices"])
        self.assertEqual({"api-1": ["a"]}, record["finding_slices"])
        self.assertEqual(result, authorization.publish(self.contract, "api", workflow=workflow, journal=journal))
        self.assertEqual(record, authorization.verify_historical(self.contract, "api", result["path"], result["sha256"], workflow=workflow))
        (self.repo / "a.txt").write_text("later work\n")
        self.assertEqual(record, authorization.verify_historical(self.contract, "api", result["path"], result["sha256"], workflow=workflow))

    def test_does_not_invent_or_expand_authorization(self):
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        journal = workflow._load_internal("operation_journal")
        result = authorization.publish(self.contract, "api", workflow=workflow, journal=journal)
        path = Path(result["path"])
        for field in ("user_authorization", "approved_at", "edit_paths", "finding_slices"):
            with self.subTest(field=field):
                altered = copy.deepcopy(result["record"])
                altered[field] = {"a": ["b.txt"]} if field == "edit_paths" else {"api-1": ["b"]} if field == "finding_slices" else "fabricated"
                path.write_text(json.dumps(altered))
                with self.assertRaises(ValueError):
                    authorization.verify_historical(self.contract, "api", path, workflow.sha(path), workflow=workflow)

    def test_legacy_run_does_not_gain_automatic_authorization(self):
        self.start_repo_recovery(finding_names=("a",))
        with self.assertRaisesRegex(ValueError, "original autonomous authorization"):
            authorization.publish(self.contract, "api", workflow=workflow, journal=workflow._load_internal("operation_journal"))

    def test_historical_authorization_survives_later_slice_reacceptance(self):
        self.start_repo_recovery(finding_names=("a",), autonomous=True)
        result = authorization.publish(self.contract, "api", workflow=workflow, journal=workflow._load_internal("operation_journal"))
        self.authorize_repo_slice_repairs(edit_paths={"a": ["a.txt"]}, recertify=("b",))
        self.repair_repo_slice("a")
        self.assertEqual(result["record"], authorization.verify_historical(self.contract, "api", result["path"],
                                                                            result["sha256"], workflow=workflow))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, SliceRepoRepairAuthorizationTests) for name in (
        "test_binds_existing_user_authorization_and_replays_after_edits", "test_does_not_invent_or_expand_authorization",
        "test_legacy_run_does_not_gain_automatic_authorization", "test_historical_authorization_survives_later_slice_reacceptance"))
