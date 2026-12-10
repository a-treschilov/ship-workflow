"""A slicer recommendation cannot change the approved requirements or autonomy."""

import importlib.util
import json
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib/autonomous_slicer_selection.py"
spec = importlib.util.spec_from_file_location("ship_test_slicer_selection", path)
selection = importlib.util.module_from_spec(spec)
spec.loader.exec_module(selection)
result_path = path.with_name("agent_result.py")
result_spec = importlib.util.spec_from_file_location("ship_test_slicer_agent_result", result_path)
agent_result = importlib.util.module_from_spec(result_spec)
result_spec.loader.exec_module(agent_result)


class AutonomousSlicerSelectionTests(unittest.TestCase):
    def setUp(self):
        self.value = {"run_id": "run-1", "repos": ["api"],
            "criteria": [{"id": "a", "repos": ["api"], "mandatory": True}],
            "autonomy": {"approved_by": "user", "user_authorization": "implement", "approved_at": "2026-01-01T00:00:00Z"}}
        self.proposal = {"repo": "api", "recommendation": "sliced", "reason": "two behaviors",
            "max_parallel": 3, "unknowns": [], "risks": [], "cross_slice_criteria": ["a"],
            "slices": [{"id": "one", "contributions": [{"criterion_id": "a", "part": "first"}]},
                       {"id": "two", "contributions": [{"criterion_id": "a", "part": "second"}]}]}

    def choose(self):
        return selection.select(self.value, "api", self.proposal, authorization="implement",
                                operation_end_at="2026-01-01T00:01:00Z", approved_at="2026-01-01T00:02:00Z")

    def test_selects_sequential_schedule_without_changing_contributions(self):
        result = self.choose()
        self.assertEqual("sliced", result["decision"])
        self.assertEqual(1, result["schedule"]["max_parallel"])
        self.assertEqual(self.proposal["slices"], result["schedule"]["slices"])
        result["schedule"]["slices"][0]["id"] = "changed"
        self.assertEqual("one", self.proposal["slices"][0]["id"])

    def test_refuses_missing_criteria_and_changed_authorization(self):
        self.value["criteria"].append({"id": "missing", "repos": ["api"], "mandatory": True})
        with self.assertRaisesRegex(ValueError, "omits"):
            self.choose()
        self.value["autonomy"]["user_authorization"] = "different"
        with self.assertRaisesRegex(ValueError, "authorized"):
            self.choose()

    def test_malformed_contribution_is_a_validation_failure(self):
        self.proposal["slices"][0]["contributions"][0]["criterion_id"] = ["not", "an", "id"]
        with self.assertRaisesRegex(ValueError, "contributions"):
            self.choose()

    def test_single_does_not_invent_a_schedule(self):
        self.proposal["recommendation"] = "single"
        self.assertEqual({"decision": "unsliced", "schedule": None}, self.choose())
        self.value["autonomous_slicing_required"] = ["api"]
        with self.assertRaisesRegex(ValueError, "explicitly required"):
            self.choose()

    def test_requires_an_identified_single_observed_proposal(self):
        def stream(text):
            return "\n".join(json.dumps(item) for item in [
                {"type": "thread.started", "thread_id": "slicer-1"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                {"type": "turn.completed", "usage": {}}])
        output = json.dumps(self.proposal) + "\n\n| slice | scope |\n| --- | --- |"
        result = selection.decode_result("codex", stream(output), "api", agent_result=agent_result)
        self.assertEqual("slicer-1", result["session_id"])
        self.assertEqual(self.proposal, result["proposal"])
        nested = dict(self.proposal)
        nested["detail"] = {"status": "blocked", "reason": "an example of a conditional blocker"}
        self.assertEqual(nested, selection.decode_result("codex", stream(json.dumps(nested)), "api",
                                                          agent_result=agent_result)["proposal"])
        with self.assertRaisesRegex(ValueError, "one proposal"):
            selection.decode_result("codex", stream(output + "\n" + json.dumps(self.proposal)), "api", agent_result=agent_result)
        with self.assertRaises(ValueError):
            selection.decode_result("codex", stream(output), "other", agent_result=agent_result)
        blocked = selection.decode_result("codex", stream(json.dumps({"status": "blocked", "reason": "missing input"})),
                                          "api", agent_result=agent_result)
        self.assertEqual("missing input", blocked["reason"])


if __name__ == "__main__":
    unittest.main()
