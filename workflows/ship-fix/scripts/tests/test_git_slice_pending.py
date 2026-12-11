"""Unregistered Git work is never assigned to an unobserved operation."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from test_slice_recovery import workflow

path = Path(__file__).resolve().parents[2] / "lib/git_slice_pending.py"
spec = importlib.util.spec_from_file_location("ship_test_git_slice_pending", path)
pending = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pending)


class GitSlicePendingTests(unittest.TestCase):
    def test_previously_reconciled_path_is_not_reclassified_as_new_work(self):
        start = {"agent_id": "author-a", "integration_checkpoint_sha256": "checkpoint",
                 "slice_git_integration_inventory": {}}
        context = {"start": start, "task": {"touched": []}}
        names = SimpleNamespace(changed=lambda *args, **kwargs: {"a.txt"}, keys=lambda items: set(items))
        facade = SimpleNamespace(require=workflow.require, guarded_load=lambda *args: {}, state=workflow.state,
                                 scope_input=lambda value, contract: value, source_names=lambda *args: names)
        with patch.object(pending.scope, "verify_phase_context", return_value=context), \
             patch.object(pending.agent, "load_task", return_value={"role": "implementer", "session_id": "author-a"}), \
             patch.object(pending.agent, "validate_dispatch"), \
             patch.object(pending.agent, "inspect", return_value={"status": "running"}), \
             patch.object(pending.inventory, "genesis", return_value={}), \
             patch.object(pending.inventory, "capture", return_value={}), \
             patch.object(pending.inventory, "verify_observation", return_value={}), \
             patch.object(pending.inventory, "verify_phase_report") as report:
            self.assertEqual([], pending.observe("/run/contract.json", {}, "repo", "slice", "phase", {},
                                                 workflow=facade, prior_paths=["a.txt"]))
            report.assert_not_called()

    def test_rejoins_attempt_after_both_scope_and_technical_failures(self):
        value = {"autonomy": {"technical_retries": 1, "scope_reconciliation_retries": 1}}
        observed_counts = []
        def validate(*args, details, **kwargs):
            observed_counts.append(args[7])
            details["reconciled"] = ["a.txt"]
        retry = SimpleNamespace(identifier=lambda digest, number: "phase-" + str(number), validate_chain=validate)
        present = {"phase-0-end.json", "phase-1-end.json", "phase-2-start.json", "phase-2-task.json"}
        facade = SimpleNamespace(guarded_exists=lambda path, value: path.name in present,
                                 guarded_load=lambda path, value: {"status": "blocked"})
        with patch.object(pending, "load", return_value=retry), patch.object(pending, "observe", return_value=["b.txt"]) as observe:
            paths = pending.allowed("/run/contract.json", value, "repo", "slice", "/checkpoint", "digest", {}, {},
                                    "2026-01-01T00:00:00Z", workflow=facade)
        self.assertEqual([2], observed_counts)
        self.assertEqual(["a.txt", "b.txt"], paths)
        self.assertEqual({"a.txt"}, observe.call_args.kwargs["prior_paths"])

    def test_refuses_unobserved_or_wrong_author_before_reading_source(self):
        start = {"agent_id": "author-a"}
        context = {"start": start}
        facade = SimpleNamespace(require=workflow.require, guarded_load=lambda *args: {})
        with patch.object(pending.scope, "verify_phase_context", return_value=context), \
             patch.object(pending.agent, "load_task", return_value={"role": "implementer", "session_id": "author-a"}), \
             patch.object(pending.agent, "validate_dispatch"), \
             patch.object(pending.agent, "inspect", return_value={"status": "absent"}), \
             patch.object(pending.inventory, "capture") as capture:
            with self.assertRaisesRegex(ValueError, "lacks an observed author"):
                pending.observe("/run/contract.json", {}, "repo", "a", "phase", {}, workflow=facade)
            capture.assert_not_called()
        with patch.object(pending.scope, "verify_phase_context", return_value=context), \
             patch.object(pending.agent, "load_task", return_value={"role": "implementer", "session_id": "other"}), \
             patch.object(pending.agent, "validate_dispatch"), \
             patch.object(pending.inventory, "capture") as capture:
            with self.assertRaisesRegex(ValueError, "another author"):
                pending.observe("/run/contract.json", {}, "repo", "a", "phase", {}, workflow=facade)
            capture.assert_not_called()
