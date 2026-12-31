"""Deadline checks preserve their binding through a symlinked run path."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from autonomous_schedule_fixtures import schedule


class JournalDeadlineAliasTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="deadline-alias-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.run = self.root / "run-1"
        self.run.mkdir()
        self.c = {"run_id": "run-1", "autonomy": {"deadline_seconds": 86400}}
        self.contract = str(self.run / "contract.json")
        Path(self.contract).write_text(json.dumps(self.c))
        self.meta = {"run_id": "run-1", "started_at": "2026-01-01T00:00:00+00:00"}
        (self.run / "run.json").write_text(json.dumps(self.meta))

    def test_deadline_reads_sealed_binding_through_a_run_alias(self):
        alias = self.root / "run-alias"
        alias.symlink_to(self.run, target_is_directory=True)
        contract = alias / "contract.json"
        operations = self.run / "operations"
        operations.mkdir(exist_ok=True)
        deadline = datetime.fromisoformat(self.meta["started_at"]) + timedelta(seconds=self.c["autonomy"]["deadline_seconds"])
        binding = {"schema_version": 1, "run_id": self.c["run_id"], "contract_path": str(contract),
                   "contract_sha256": schedule.journal.file_sha256(Path(self.contract)),
                   "run_sha256": schedule.journal.file_sha256(self.run / "run.json"),
                   "started_at": self.meta["started_at"], "deadline_at": deadline.isoformat()}
        (operations / "scheduler-start.json").write_text(json.dumps(binding))
        self.assertEqual(deadline, schedule.journal.autonomous_deadline(str(contract)))
        self.assertEqual(deadline, schedule.journal.autonomous_deadline(str(contract),
                         expected_contract_sha256=binding["contract_sha256"]))
        (self.run / "run.json").write_text("{}")
        with self.assertRaises((ValueError, KeyError)):
            schedule.journal.autonomous_deadline(str(contract))

    def test_bound_deadline_rejects_changed_contract_and_inherited_exclusion(self):
        operations = self.run / "operations"
        operations.mkdir()
        digest = schedule.journal.file_sha256(Path(self.contract))
        deadline = datetime.fromisoformat(self.meta["started_at"]) + timedelta(seconds=self.c["autonomy"]["deadline_seconds"])
        binding = {"schema_version": 1, "run_id": self.c["run_id"], "contract_path": self.contract,
                   "contract_sha256": digest, "run_sha256": schedule.journal.file_sha256(self.run / "run.json"),
                   "started_at": self.meta["started_at"], "deadline_at": deadline.isoformat()}
        (operations / "scheduler-start.json").write_text(json.dumps(binding))
        self.assertEqual(deadline, schedule.journal.autonomous_deadline(self.contract, expected_contract_sha256=digest))
        policy = ((str(self.run), ("run.json",)),)
        with patch.object(schedule.journal, "read", wraps=schedule.journal.read) as captured:
            with self.assertRaisesRegex(ValueError, "read_excludes"):
                schedule.journal.autonomous_deadline(self.contract, inherited_policy=policy,
                                                     expected_contract_sha256=digest)
            self.assertNotIn(self.run / "run.json", [call.args[0] for call in captured.call_args_list])
        Path(self.contract).write_text(json.dumps({**self.c, "autonomy": {"deadline_seconds": 999999}}))
        with self.assertRaisesRegex(ValueError, "contract changed"):
            schedule.journal.autonomous_deadline(self.contract, expected_contract_sha256=digest)

    def test_bound_deadline_rejects_replacement_during_observation(self):
        operations = self.run / "operations"
        operations.mkdir()
        digest = schedule.journal.file_sha256(Path(self.contract))
        deadline = datetime.fromisoformat(self.meta["started_at"]) + timedelta(seconds=self.c["autonomy"]["deadline_seconds"])
        binding = {"schema_version": 1, "run_id": self.c["run_id"], "contract_path": self.contract,
                   "contract_sha256": digest, "run_sha256": schedule.journal.file_sha256(self.run / "run.json"),
                   "started_at": self.meta["started_at"], "deadline_at": deadline.isoformat()}
        (operations / "scheduler-start.json").write_text(json.dumps(binding))
        original_read = schedule.journal.read
        def substitute(path):
            result = original_read(path)
            if Path(path) == self.run / "run.json":
                Path(self.contract).write_text("{}")
            return result
        with patch.object(schedule.journal, "read", side_effect=substitute):
            with self.assertRaisesRegex(ValueError, "contract changed"):
                schedule.journal.autonomous_deadline(self.contract, expected_contract_sha256=digest)

    def test_contract_alias_cannot_read_excluded_target_run_metadata(self):
        target = self.root / "other"
        target.mkdir()
        contract = target / "contract.json"
        contract.write_text(json.dumps({**self.c, "repo_paths": {"api": str(self.root)},
                                        "read_excludes": {"api": ["other/run.json"]}}))
        secret = target / "run.json"
        secret.write_text(json.dumps(self.meta))
        Path(self.contract).unlink()
        Path(self.contract).symlink_to(contract)
        operations = self.run / "operations"
        operations.mkdir()
        (operations / "scheduler-start.json").write_text("{}")
        digest = schedule.journal.file_sha256(contract)
        for kwargs in ({}, {"expected_contract_sha256": digest}):
            with self.subTest(kwargs=kwargs), patch.object(schedule.journal, "read", wraps=schedule.journal.read) as captured:
                with self.assertRaisesRegex(ValueError, "read_excludes"):
                    schedule.journal.autonomous_deadline(self.contract, **kwargs)
                self.assertNotIn(secret, [call.args[0] for call in captured.call_args_list])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(loader.loadTestsFromName(name, JournalDeadlineAliasTests) for name in (
        "test_deadline_reads_sealed_binding_through_a_run_alias", "test_bound_deadline_rejects_changed_contract_and_inherited_exclusion",
        "test_bound_deadline_rejects_replacement_during_observation",
        "test_contract_alias_cannot_read_excluded_target_run_metadata"))
