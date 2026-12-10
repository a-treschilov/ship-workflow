"""Only an observed completed agent response may supply a blocker reason."""

import importlib.util
import json
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib/agent_operation.py"
spec = importlib.util.spec_from_file_location("ship_test_blocker_reason_agent", path)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class AgentBlockerReasonTests(unittest.TestCase):
    def test_only_a_completed_observed_blocker_supplies_a_reason(self):
        text = json.dumps({"status": "blocked", "reason": "Missing context"})
        observation = {"status": "result", "agent": {"status": "completed", "result": text}}
        self.assertEqual("Missing context", agent.reported_blocker_reason(observation))
        self.assertEqual("Missing context", agent.reported_blocker_reason({**observation, "status": "recovered-result"}))
        for changed in ({**observation, "status": "incomplete-result"},
                        {**observation, "status": "running"},
                        {**observation, "agent": {"status": "failed", "result": text}},
                        {**observation, "agent": {"status": "completed", "result": "not JSON"}},
                        {**observation, "agent": {"status": "completed", "result": '{"status": [], "reason": "bad"}'}},
                        {**observation, "agent": {"status": "completed", "result": '{"status":"done","reason":"bad"}'}}):
            with self.subTest(observation=changed):
                self.assertIsNone(agent.reported_blocker_reason(changed))


if __name__ == "__main__":
    unittest.main()
