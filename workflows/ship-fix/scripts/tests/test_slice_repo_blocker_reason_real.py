"""The original slice author can report why a repo repair cannot continue."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests, dispatch, workflow


class ReportedBlocker(Exception):
    def __init__(self, result):
        self.result = result


class SliceRepoBlockerReasonTests(SliceRepoRealDispatchTests):
    def test_original_author_reason_survives_the_blocked_operation(self):
        original_write = Path.write_text
        actual_advance = dispatch.advance
        answer = json.dumps({"status": "blocked", "reason": "Missing integration dependency"})
        events = [{"type": "thread.started", "thread_id": "author-a"},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
                  {"type": "turn.completed", "usage": {}}]
        blocker = ('#!' + sys.executable + '\nimport json,sys\nsys.stdin.read()\nfor e in '
                   + repr(events) + ': print(json.dumps(e))\n')

        def write(path, data, *args, **kwargs):
            if path == self.executable and 'task_path=prompt.split("Use the assigned task "' in data:
                data = blocker
            return original_write(path, data, *args, **kwargs)

        def advance(*args, **kwargs):
            result = actual_advance(*args, **kwargs)
            if result.get("status") == "blocked":
                raise ReportedBlocker(result)
            return result

        with patch.object(Path, "write_text", write), patch.object(dispatch, "advance", side_effect=advance):
            with self.assertRaises(ReportedBlocker) as raised:
                self.exercise_repo_recovery()
        result = raised.exception.result
        self.assertEqual("Missing integration dependency", result["reason"])
        self.assertEqual("needs-fix", workflow.history(self.run / "api")[-1][2]["status"])
        self.assertEqual(1, len(list((self.run / "operations").glob("auto-slice-repo-repair-*-task.json"))))


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceRepoBlockerReasonTests("test_original_author_reason_survives_the_blocked_operation")])
