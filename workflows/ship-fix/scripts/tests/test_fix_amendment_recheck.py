"""Rechecking a verified fix requires a genuinely later approved addition."""

from datetime import datetime
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest


path = Path(__file__).resolve().parents[2] / "lib" / "fix_amendment_recheck.py"
spec = importlib.util.spec_from_file_location("fix_amendment_recheck_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def require(condition, message):
    if not condition:
        raise ValueError(message)


class FixAmendmentRecheckTests(unittest.TestCase):
    def setUp(self):
        self.previous = {"status": "verified", "assessment_path": "/run/assessment.json",
                         "artifact_hashes": {"/run/assessment.json": "sealed"}}
        self.value = {"workflow": "fix"}
        self.workflow = SimpleNamespace(require=require, absolute_file=lambda path, value: Path(path),
            guarded_sha=lambda path, value: "sealed", guarded_load=lambda path, value: {
                "criteria": [{"criterion_id": "original"}]}, timestamp=datetime.fromisoformat)
        self.registration = {"at": "2026-01-03T00:00:00+00:00", "sha256": "addition-hash",
                             "path": "/run/addition.json", "state_path": "/run/state.json", "criteria": [
                                 {"id": "added", "mandatory": True, "repos": ["api"]}]}

    def test_only_later_approved_missing_applicable_criteria_trigger_recheck(self):
        result = module.gap(self.value, "api", self.previous, [self.registration], workflow=self.workflow,
                            verified_at="2026-01-02T00:00:00+00:00", as_of="2026-01-04T00:00:00+00:00")
        self.assertEqual(["added"], result["criterion_ids"])
        self.assertEqual(["addition-hash"], result["amendment_sha256s"])
        self.assertEqual([], module.gap(self.value, "api", self.previous, [self.registration], workflow=self.workflow,
                                       verified_at="2026-01-04T00:00:00+00:00")["criterion_ids"])
        self.assertEqual([], module.gap(self.value, "api", self.previous, [self.registration], workflow=self.workflow,
                                       verified_at="2026-01-02T00:00:00+00:00",
                                       as_of="2026-01-02T12:00:00+00:00")["criterion_ids"])

    def test_unsealed_assessment_is_rejected(self):
        self.previous["artifact_hashes"] = {}
        with self.assertRaisesRegex(ValueError, "not sealed"):
            module.gap(self.value, "api", self.previous, [self.registration], workflow=self.workflow,
                       verified_at="2026-01-02T00:00:00+00:00")

    def test_cross_repository_addition_is_rechecked_at_its_assessment_repo(self):
        self.registration["criteria"] = [
            {"id": "api.local", "mandatory": True, "repos": ["api"]},
            {"id": "shared", "mandatory": True, "repos": ["api", "web"], "assessment_repo": "web"},
            {"id": "optional", "mandatory": False, "repos": ["api", "web"]},
        ]
        def ids(repo):
            return module.gap(self.value, repo, self.previous, [self.registration], workflow=self.workflow,
                              verified_at="2026-01-02T00:00:00+00:00")["criterion_ids"]
        self.assertEqual(["api.local"], ids("api"))
        self.assertEqual(["shared"], ids("web"))
        self.assertEqual([], ids("other"))
