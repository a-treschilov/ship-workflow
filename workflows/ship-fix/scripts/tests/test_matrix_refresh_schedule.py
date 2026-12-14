"""Schedule missing amendment mappings before autonomous pre-review."""

from datetime import datetime, timezone
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


path = Path(__file__).resolve().parents[2] / "lib" / "autonomous_schedule.py"
spec = importlib.util.spec_from_file_location("matrix_refresh_schedule_unit", path)
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)


class MatrixRefreshScheduleTests(unittest.TestCase):
    def test_scheduler_waits_for_refresh_and_passes_result_to_gate(self):
        value = {"repos": ["api"], "workflow": "fix", "_fix_amendments": [{"criteria": []}],
                 "pre_review_checks": {"api": [{"kind": "empirical"}]},
                 "telemetry_policy": {"agent_gate_repair_required": True}}
        events = [(1, Path("/run/api/state-1.json"), {"status": "edited-unverified"})]
        refresh = Mock(return_value={"status": "running", "phase_id": "p"})
        gate = Mock(return_value={"status": "pre-review-passed"})
        deadline = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with patch.object(schedule.workflow, "digest", return_value={"status": "ok", "current_status": "edited-unverified"}), \
             patch.object(schedule.workflow, "history", return_value=events), \
             patch.object(schedule.workflow, "validate_history"), \
             patch.object(schedule, "load", return_value=SimpleNamespace(advance=refresh)), \
             patch.object(schedule.gate_repair, "advance", gate):
            result = schedule._step(Path("/project"), Path("/run/contract.json"), value, "codex", "/codex", deadline)
            self.assertEqual("running", result["status"])
            gate.assert_not_called()
            mapping = {"status": "ready", "phase_id": "p", "matrix_path": "/run/matrix.json"}
            refresh.return_value = mapping
            result = schedule._step(Path("/project"), Path("/run/contract.json"), value, "codex", "/codex", deadline)
            self.assertEqual("pre-review-passed", result["status"])
            self.assertEqual(mapping, gate.call_args.kwargs["matrix_refresh"])
