"""Synthetic transcript/run accounting fixtures, no real agent calls."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve()
INSTALLED = HERE.parents[4].name == ".agents"
WORKSPACE = HERE.parents[5] if INSTALLED else HERE.parents[4]
SKILLS = WORKSPACE / (".agents/skills" if INSTALLED else "skills")
spec = importlib.util.spec_from_file_location("telemetry", SKILLS / "ship-analyze/telemetry.py")
telemetry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(telemetry)


class TelemetryFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="telemetry-fixture-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        ocx_patch = patch.object(telemetry, "OCX_LOG", self.root / "usage.jsonl")
        ocx_patch.start()
        self.addCleanup(ocx_patch.stop)
        self.project = self.root / "project"
        self.project.mkdir()
        self.run = self.root / "run-1"
        self.run.mkdir()
        self.save(self.run / "contract.json", {"schema_version": 2, "workflow": "fix", "repos": ["api"]})
        self.save(self.run / "run.json", {"run_id": "run-1", "workflow": "fix", "session_id": "session-1",
                                          "started_at": "2026-10-12T00:00:00Z"})
        self.transcript = self.project / "session-1/subagents/agent-author.jsonl"

    def save(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
        return path

    def phase(self, identifier, phase, start, end=None, agent="author", **kwargs):
        data = {"schema_version": 2, "run_id": self.run.name, "workflow": "fix", "phase_id": identifier,
                "phase": phase, "repo": "api", "event": "phase-start", "at": start, "agent_id": agent, **kwargs}
        path = self.save(self.run / f"telemetry/{identifier}-start.json", data)
        if end:
            self.save(self.run / f"telemetry/{identifier}-end.json", {
                **data, "event": "phase-end", "at": end, "status": "passed",
                "start_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})

    def message(self, identifier, moment, usage=None, model="model-a"):
        return {"type": "assistant", "timestamp": moment,
                "message": {"id": identifier, "model": model, "usage": usage if usage is not None else {
                    "input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 3}}}

    def write_messages(self, messages):
        self.transcript.parent.mkdir(parents=True, exist_ok=True)
        self.transcript.write_text("\n".join(json.dumps(x) for x in messages))

    def analyze(self):
        return telemetry.analyze(self.run, self.project)

    def ocx_row(self, identifier="ocx-a", **changes):
        return {"requestId": identifier, "timestamp": int(telemetry.at("2026-10-12T00:00:30Z").timestamp() * 1000),
                "model": "actual-model", "usageStatus": "reported", "usage": {
                    "inputTokens": 40, "outputTokens": 9, "cacheReadInputTokens": 20,
                    "cacheCreationInputTokens": 3}, **changes}

    def write_ocx(self, rows):
        telemetry.OCX_LOG.write_text("\n".join(json.dumps(r) for r in rows))

    def routed(self, identifier="ocx-a", moment="2026-10-12T00:00:30Z", usage=None):
        return {**self.message(identifier, moment, usage), "requestId": identifier}
