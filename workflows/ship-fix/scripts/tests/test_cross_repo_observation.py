"""Exercise source-bound cross-repository checker observations."""

import hashlib
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from lifecycle_context import workflow

MODULE = Path(__file__).resolve().parents[2] / "lib/cross_repo_observation.py"
spec = importlib.util.spec_from_file_location("cross_repo_observation", MODULE)
observation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observation)


class CrossRepoObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.run = self.root / "run"
        self.repo = self.root / "producer"
        self.repo.mkdir()
        (self.run / "producer").mkdir(parents=True)
        self.source = self.repo / "source.txt"
        self.source.write_text("verified producer\n")
        self.manifest = self.run / "producer/source.json"
        self.manifest.write_text(json.dumps(workflow.state.capture(self.repo, ["source.txt"])))
        self.state_path = self.run / "producer/state-1.json"
        now = datetime.now(timezone.utc)
        self.event = {"status": "verified", "at": (now - timedelta(minutes=1)).isoformat(),
                      "source_manifest": str(self.manifest), "scope": ["source.txt"], "source_scope": [],
                      "artifact_hashes": {str(self.manifest): self.sha(self.manifest)}}
        self.state_path.write_text(json.dumps(self.event))
        self.events = [(1, self.state_path, self.event)]
        self.value = {"repos": ["producer", "consumer"], "repo_paths": {"producer": str(self.repo)},
                      "criteria": [{"id": "shared", "mandatory": True, "repos": ["producer", "consumer"],
                                    "assessment_repo": "consumer"}]}
        self.access = SimpleNamespace(history=lambda *_: self.events, validate_history=lambda *_: None,
            guarded_sha=lambda path, _: self.sha(path), require=workflow.require,
            timestamp=workflow.timestamp, event_manifest=lambda _v, _r, event: json.loads(Path(event["source_manifest"]).read_text()),
            fresh=self.fresh, fresh_non_git_inventory=lambda *_: None)
        self.contract = self.run / "contract.json"

    @staticmethod
    def sha(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def fresh(self, _value, _repo, path, scope, excludes):
        expected = json.loads(Path(path).read_text())
        current = workflow.state.capture(self.repo, scope, excludes)
        workflow.state.match_source(expected, current)
        return current

    def test_records_verified_sources_and_refuses_live_source_or_manifest_tampering(self):
        bound = observation.observe(self.contract, self.value, "consumer", workflow=self.access)
        self.assertEqual(["shared"], bound["dependencies"][0]["criteria"])
        sealed = observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access, current=True)
        self.assertEqual(sorted([str(self.state_path), str(self.manifest)]), sealed)
        forged_manifest = self.run / "producer/forged.json"
        forged_manifest.write_bytes(self.manifest.read_bytes())
        forged = {**bound, "dependencies": [{**bound["dependencies"][0], "source_manifest": str(forged_manifest),
                                               "source_sha256": self.sha(forged_manifest)}]}
        with self.assertRaisesRegex(ValueError, "producer source changed"):
            observation.verify(self.contract, self.value, "consumer", forged, workflow=self.access)
        self.source.write_text("concurrent edit\n")
        with self.assertRaisesRegex(ValueError, "Stale certification"):
            observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access, current=True)
        observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access, current=False)
        self.manifest.write_text(self.manifest.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "source changed"):
            observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access)

    def test_rejects_an_unverified_or_later_producer_and_a_missing_dependency(self):
        self.event["status"] = "reviewed"
        with self.assertRaisesRegex(ValueError, "verified producer"):
            observation.observe(self.contract, self.value, "consumer", workflow=self.access)
        self.event["status"] = "verified"
        bound = observation.observe(self.contract, self.value, "consumer", workflow=self.access)
        with self.assertRaisesRegex(ValueError, "dependencies differ"):
            observation.verify(self.contract, self.value, "consumer", {**bound, "dependencies": []}, workflow=self.access)
        self.value["criteria"][0]["assessment_repo"] = "producer"
        with self.assertRaisesRegex(ValueError, "must precede"):
            observation.required(self.value, "producer")

    def test_historical_observation_rejects_a_producer_that_was_already_superseded(self):
        bound = observation.observe(self.contract, self.value, "consumer", workflow=self.access)
        now = datetime.now(timezone.utc)
        later_path = self.run / "producer/state-2.json"
        later = {**self.event, "at": (now + timedelta(seconds=1)).isoformat()}
        later_path.write_text(json.dumps(later))
        self.events.append((2, later_path, later))
        observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access, as_of=now.isoformat())
        with self.assertRaisesRegex(ValueError, "not current at checker start"):
            observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access,
                               as_of=(now + timedelta(seconds=2)).isoformat())
        with self.assertRaisesRegex(ValueError, "history advanced"):
            observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access, current=True)

    def test_current_verification_detects_producer_transition_during_capture(self):
        bound = observation.observe(self.contract, self.value, "consumer", workflow=self.access)
        original = self.access.fresh
        def transition(*args):
            result = original(*args)
            later_path = self.run / "producer/state-2.json"
            later_path.write_text(json.dumps(self.event))
            self.events.append((2, later_path, self.event))
            return result
        self.access.fresh = transition
        with self.assertRaisesRegex(ValueError, "changed during verification"):
            observation.verify(self.contract, self.value, "consumer", bound, workflow=self.access, current=True)

    def test_checker_handoff_carries_each_producer_read_exclusion(self):
        access = SimpleNamespace(repo_read_excludes=lambda _value, repo: ("private",) if repo == "producer" else ())
        marker = observation.read_policy_marker(self.value, "consumer", workflow=access)
        self.assertEqual({"producer": ["private"]}, json.loads(marker.split("=", 1)[1]))

    def test_multiple_shared_criteria_collect_every_earlier_participant(self):
        value = {"repos": ["a", "b", "c"], "criteria": [
            {"id": "all", "mandatory": True, "repos": ["a", "b", "c"], "assessment_repo": "c"},
            {"id": "pair", "mandatory": True, "repos": ["a", "c"], "assessment_repo": "c"}]}
        self.assertEqual({"a": ["all", "pair"], "b": ["all"]}, observation.required(value, "c"))
