"""Isolated workflow tests; set SHIP_TEST_TMPDIR to the session scratchpad."""

import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile


SCRIPT = Path(__file__).resolve().parents[1] / "ship_state.py"
spec = importlib.util.spec_from_file_location("ship_state", SCRIPT)
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)


def finding(identifier="api-1", status="new"):
    return {"id": identifier, "file": "source.txt", "line": 1, "severity": "Warning",
            "status": status, "category": "Logic", "description": "Incorrect branch",
            "recommendation": "Fix the branch", "failure_scenario": "Null returns the wrong value",
            "verification_expectation": "Test null and non-null values", "criterion_ids": []}


class StateFixture:
    def setUp(self):
        scratch = os.environ.get("SHIP_TEST_TMPDIR")
        if not scratch:
            self.fail("Set SHIP_TEST_TMPDIR to the session scratchpad; do not use system temp")
        self.temp = tempfile.TemporaryDirectory(dir=scratch, prefix="ship-state-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.base = self.root / "baselines"
        self.source = self.repo / "source.txt"
        self.source.write_text("original\n")
        self.git("init", "-q")
        self.git("add", ".")
        # Local fixture index is enough; avoid commits and any user/global hooks.
        self.manifest = state.capture(self.repo, ["source.txt"])

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def save(self, name, value):
        path = self.root / name
        state.write_once(path, value)
        return path

    def review(self, entries=None, round_number=1):
        return {"repo": "api", "round": round_number, "source_fingerprint": self.manifest["fingerprint"],
                "coverage": {"read": ["source.txt"], "skipped": []},
                "findings": [finding()] if entries is None else entries}

    def evidence_record(self):
        before = self.save("before.json", self.manifest)
        after = self.save("after.json", self.manifest)
        log = self.root / "check.log"
        log.write_text("Relevant assertion passed\n")
        return {"criterion_id": "item.ac-1", "producer": "orchestrator", "kind": "empirical",
                "status": "passed", "command": "test the fixture", "exit_code": 0,
                "environment": "scratch fixture", "data_scope": "null case",
                "before_manifest": str(before), "after_manifest": str(after),
                "artifact_paths": [str(log)]}
