"""Agent completion classification without dispatch artifacts."""

import importlib.util
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib/agent_operation.py"
spec = importlib.util.spec_from_file_location("agent_operation_unit", path)
agent_operation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_operation)


class AgentOperationUnitTests(unittest.TestCase):
    def test_fenced_agent_blocker_is_not_accepted_as_phase_success(self):
        observation = {"agent": {"status": "completed", "result": '```json\n{"status":"blocked"}\n```'}}
        with self.assertRaisesRegex(ValueError, "incomplete phase"):
            agent_operation.require_phase_status(observation, "passed")

    def test_malformed_status_is_left_to_the_phase_decoder(self):
        observation = {"agent": {"status": "completed", "result": '{"status": []}'}}
        agent_operation.require_phase_status(observation, "passed")
