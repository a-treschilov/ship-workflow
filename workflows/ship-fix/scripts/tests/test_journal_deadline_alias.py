"""Deadline checks preserve their binding through a symlinked run path."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest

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
        (self.run / "run.json").write_text("{}")
        with self.assertRaises((ValueError, KeyError)):
            schedule.journal.autonomous_deadline(str(contract))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([loader.loadTestsFromName("test_deadline_reads_sealed_binding_through_a_run_alias", JournalDeadlineAliasTests)])
