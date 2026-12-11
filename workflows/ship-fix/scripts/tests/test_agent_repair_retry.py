"""Technical repair retries never hide a reported completed repair."""

import importlib.util
import json
from pathlib import Path
import unittest
from types import SimpleNamespace

MODULE = Path(__file__).resolve().parents[2] / "lib" / "agent_repair_retry.py"
spec = importlib.util.spec_from_file_location("repair_retry", MODULE)
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


class RepairRetryTests(unittest.TestCase):
    def test_only_unsubmitted_technical_failures_are_retryable(self):
        for status in ("process-failed", "invalid-result", "incomplete-result"):
            self.assertIsNone(retry.technical_failure({"status": status}))
            self.assertEqual(status, retry.technical_failure({"status": status}, output_unsubmitted=True))
        for body, expected in (("not json", "invalid-handoff"),
                               (json.dumps({"status": "interrupted", "reason": "context ended"}), "author-interrupted"),
                               (json.dumps({"status": "blocked", "reason": "missing permission"}), None),
                               (json.dumps({"status": "done"}), None),
                               (json.dumps({"status": "done", "applied": "/bad"}), None)):
            with self.subTest(body=body):
                self.assertEqual(expected, retry.technical_failure(
                    {"status": "result", "agent": {"status": "completed", "result": body}}))

    def test_failed_stream_is_checked_for_reported_completion_or_blocker(self):
        def output(message):
            return (json.dumps({"type": "thread.started", "thread_id": "writer"}) + "\n" +
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": message}}) + "\n").encode()
        for message, expected in (("not json", True), (json.dumps({"status": "interrupted"}), True),
                                  (json.dumps({"status": "done"}), False),
                                  (json.dumps({"status": "blocked", "reason": "credentials"}), False)):
            with self.subTest(message=message):
                stub = SimpleNamespace(load_task=lambda *_args, **_kw: {"host": "codex"},
                                       verified_output=lambda *_args: output(message))
                self.assertEqual(expected, retry.unsubmitted_output(Path("/tmp"), "phase",
                    {"process": {"stdout_sha256": "sha"}}, agent_operation=stub))
        malformed = SimpleNamespace(load_task=lambda *_args, **_kw: {"host": "codex"},
                                    verified_output=lambda *_args: b"{broken")
        self.assertFalse(retry.unsubmitted_output(Path("/tmp"), "phase",
                         {"process": {"stdout_sha256": "sha"}}, agent_operation=malformed))

    def test_unknown_failed_host_event_cannot_be_assumed_unsubmitted(self):
        stub = SimpleNamespace(load_task=lambda *_args, **_kw: {"host": "codex"},
                               verified_output=lambda *_args: b'{"type":"unknown.event"}\n')
        self.assertFalse(retry.unsubmitted_output(Path("/tmp"), "phase",
                         {"process": {"stdout_sha256": "sha"}}, agent_operation=stub))

    def test_failed_resumed_session_with_different_identity_is_not_retryable(self):
        stub = SimpleNamespace(load_task=lambda *_args, **_kw: {"host": "codex", "session_id": "expected"},
                               verified_output=lambda *_args: b'{"type":"thread.started","thread_id":"other"}\n')
        self.assertFalse(retry.unsubmitted_output(Path("/tmp"), "phase",
                         {"session_id": "other", "process": {"stdout_sha256": "sha"}}, agent_operation=stub))
        self.assertFalse(retry.unsubmitted_output(Path("/tmp"), "phase", {"process": {"stdout_sha256": "sha"}},
                         agent_operation=stub, allow_unobserved_session=True))
        empty = SimpleNamespace(load_task=lambda *_args, **_kw: {"host": "codex", "session_id": "expected"},
                                verified_output=lambda *_args: b"")
        self.assertTrue(retry.unsubmitted_output(Path("/tmp"), "phase", {"process": {"stdout_sha256": "sha"}},
                        agent_operation=empty, allow_unobserved_session=True))

    def test_retry_reference_requires_an_absolute_path_and_content_hash(self):
        marker = retry.reference_marker({"path": "/tmp/retry.json", "sha256": "a" * 64})
        self.assertTrue(marker.startswith("REPAIR_RETRY_JSON="))
        for item in ({"path": "relative", "sha256": "a" * 64},
                     {"path": "/tmp/retry.json", "sha256": "bad"}):
            with self.subTest(item=item), self.assertRaises(ValueError):
                retry.reference_marker(item)
