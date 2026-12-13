"""A failed gate author should continue its registered partial work."""

import json
import sys
import time
import unittest
from unittest.mock import patch

from autonomous_gate_repair_fixtures import AutonomousGateRepairFixture, gate_repair, gate_repair_script
from lifecycle_context import workflow


class UnslicedGatePartialTests(AutonomousGateRepairFixture, unittest.TestCase):
    def finish_step(self, module, **kwargs):
        args = (self.project, self.contract, "api", "codex", str(self.executable))
        result = module.advance(*args, verify_models=False, **kwargs)
        deadline = time.monotonic() + 600
        while result["status"] in {"running", "uncertain"} and time.monotonic() < deadline:
            time.sleep(.1)
            result = module.advance(*args, verify_models=False, **kwargs)
        return result

    def prepare_partial_author(self, *, interrupted=False):
        script = ('''#!{python}
import json, pathlib, subprocess, sys
marker = pathlib.Path({marker!r})
if not marker.exists():
    prompt = sys.stdin.read()
    bound = json.loads(prompt.splitlines()[1])
    task = bound["task_path"]
    data = json.loads(pathlib.Path(task).read_text())
    subprocess.run([sys.executable, "-I", "-B", ".agents/workflows/ship-fix/scripts/ship_artifacts.py",
                    "--task", task, "begin-edit", "source.txt"], check=True, capture_output=True)
    (pathlib.Path(data["repo_path"]) / "source.txt").write_text("partial\\n")
    marker.write_text("failed once")
    print(json.dumps({{"type": "thread.started", "thread_id": "gate-author"}}), flush=True)
    sys.exit(1)
'''.format(python=sys.executable, marker=str(self.project / "gate-failed-once"))
            + gate_repair_script("gate-author").split("\n", 1)[1])
        if interrupted:
            script = script.replace('    sys.exit(1)\n', '''    print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":json.dumps({"status":"interrupted"})}}), flush=True)
    print(json.dumps({"type":"turn.completed","usage":{}}), flush=True)
    sys.exit(0)
''', 1)
        self.executable.write_text(script)

    def test_partial_gate_author_is_retried(self):
        self.reviewed()
        self.prepare_partial_author()
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("fixed\n", (self.repo / "source.txt").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        decisions = list((self.run / "api" / "author").glob("auto-gate-repair-*/retry-decision.json"))
        self.assertEqual(1, len(decisions))
        original = decisions[0].read_bytes()
        try:
            decisions[0].write_text("{}")
            with self.assertRaises(ValueError):
                workflow.validate_history(self.contract, "api")
        finally:
            decisions[0].write_bytes(original)

    def test_changed_source_after_failed_attempt_is_preserved(self):
        self.reviewed()
        self.prepare_partial_author()
        finish = gate_repair.phase.finish
        changed = []
        def finish_then_change(*args, **kwargs):
            result = finish(*args, **kwargs)
            if not changed and kwargs.get("status") == "blocked" and result.get("status") == "recorded":
                (self.repo / "source.txt").write_text("user work\n")
                changed.append(True)
            return result
        with patch.object(gate_repair.phase, "finish", side_effect=finish_then_change):
            result = self.finish_step(gate_repair)
        self.assertTrue(changed)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("user work\n", (self.repo / "source.txt").read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-gate-repair-*-retry-*-task.json")))

    def test_exhausted_retry_budget_preserves_partial_work(self):
        self.c["autonomy"]["technical_retries"] = 0
        self.save("contract.json", self.c)
        self.reviewed()
        self.prepare_partial_author()
        result = self.finish_step(gate_repair)
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual("Gate author technical retries exhausted", result["reason"])
        self.assertEqual("partial\n", (self.repo / "source.txt").read_text())
        self.assertFalse(list((self.run / "operations").glob("auto-gate-repair-*-retry-*-task.json")))

    def test_interrupted_handoff_preserves_partial_work(self):
        self.reviewed()
        self.prepare_partial_author(interrupted=True)
        result = self.finish_step(gate_repair)
        self.assertEqual("edited-unverified", result["status"], result)
        self.assertEqual("fixed\n", (self.repo / "source.txt").read_text())
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(UnslicedGatePartialTests(name) for name in (
        "test_partial_gate_author_is_retried", "test_changed_source_after_failed_attempt_is_preserved",
        "test_exhausted_retry_budget_preserves_partial_work", "test_interrupted_handoff_preserves_partial_work"))
