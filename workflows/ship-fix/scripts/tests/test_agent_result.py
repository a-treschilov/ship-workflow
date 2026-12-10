"""Check that CLI results have real identities and final boundaries."""

import importlib.util
import json
from pathlib import Path
import unittest


MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_result.py"
spec = importlib.util.spec_from_file_location("agent_result", MODULE)
agent_result = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent_result)


class AgentResultTests(unittest.TestCase):
    def test_codex_final_response_and_usage(self):
        events = [{"type": "thread.started", "thread_id": "thread-1"},
                  {"type": "turn.started"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
                  {"type": "turn.completed", "usage": {"input_tokens": 3}}]
        result = agent_result.codex_result("\n".join(json.dumps(event) for event in events))
        self.assertEqual("thread-1", result["session_id"])
        self.assertEqual("done", result["result"])
        self.assertEqual({"input_tokens": 3}, result["usage"])

    def test_codex_incomplete_and_duplicate_streams_are_refused(self):
        start = json.dumps({"type": "thread.started", "thread_id": "thread-1"})
        with self.assertRaisesRegex(ValueError, "identified final result"):
            agent_result.codex_result(start)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            agent_result.codex_result(start + "\n" + start)
        self.assertEqual("thread-1", agent_result.observed_session("codex", start + '\n{"incomplete":'))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            agent_result.observed_session("codex", start + "\n" + start)

    def test_codex_failure_is_preserved(self):
        events = [{"type": "thread.started", "thread_id": "thread-1"},
                  {"type": "turn.failed", "error": {"message": "quota"}}]
        result = agent_result.codex_result("\n".join(json.dumps(event) for event in events))
        self.assertEqual("failed", result["status"])
        self.assertEqual({"message": "quota"}, result["error"])

    def test_claude_identified_result_and_failure(self):
        event = {"type": "result", "session_id": "session-1", "is_error": False,
                 "result": "done", "permission_denials": []}
        self.assertEqual("completed", agent_result.claude_result(json.dumps(event))["status"])
        event["is_error"] = True
        self.assertEqual("failed", agent_result.claude_result(json.dumps(event))["status"])
        del event["session_id"]
        with self.assertRaisesRegex(ValueError, "identified"):
            agent_result.claude_result(json.dumps(event))


if __name__ == "__main__":
    unittest.main()
