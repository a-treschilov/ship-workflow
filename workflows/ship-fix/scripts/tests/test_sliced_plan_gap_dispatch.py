"""Pinpoint how an unmet criterion is routed after a sliced run."""

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace

path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
spec = importlib.util.spec_from_file_location("ship_test_sliced_plan_gap_dispatch", path)
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)


class SlicedPlanGapDispatchTests(unittest.TestCase):
    def test_sliced_gap_is_routed_to_its_recovery_coordinator(self):
        value = {"repos": ["api"], "slice_schedules": {"api": {"path": "schedule.json"}},
                 "telemetry_policy": {"agent_checker_required": True, "agent_plan_gap_required": True}}
        recovery = Mock(return_value={"status": "running", "slice_id": "a"})
        deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
        with patch.object(schedule.workflow, "digest", return_value={"status": "ok", "current_status": "gates-passed"}), \
                patch.object(schedule.workflow, "history", return_value=[(1, Path("/run/api/state.json"), {})]), \
                patch.object(schedule.workflow, "validate_history"), \
                patch.object(schedule, "load", return_value=SimpleNamespace(advance=recovery)), \
                patch.object(schedule.assessment, "advance") as assessment, \
                patch.object(schedule.gate_repair, "advance") as repair:
            result = schedule._step(Path("/project"), Path("/run/contract.json"), value, "codex", "agent", deadline)
        self.assertEqual("running", result["status"])
        recovery.assert_called_once()
        assessment.assert_not_called()
        repair.assert_not_called()


if __name__ == "__main__":
    unittest.main()
