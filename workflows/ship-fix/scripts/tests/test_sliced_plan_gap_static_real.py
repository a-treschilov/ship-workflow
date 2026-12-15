"""Exercise static dependency checks through the real plan-gap coordinator."""

import importlib.util
import json
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_sliced_plan_gap_coordinator_real import SlicedPlanGapCoordinatorRealTests
from test_sliced_dependency_gate_real import dependency_check_code, dependency_host
from test_autonomous_slice_implementation import auto, slice_accept, slice_checks, slice_review, workflow


class SlicedPlanGapStaticRealTests(SlicedPlanGapCoordinatorRealTests):
    def test_plan_gap_rechecks_static_evidence_at_dependency_checkpoint(self):
        self.exercise_static_dependency_recheck()

    def test_failed_dependency_recheck_seals_static_retry_evidence(self):
        self.exercise_static_dependency_recheck(failed_check=True)

    def exercise_static_dependency_recheck(self, failed_check=False):
        self.c["criteria"].append({**self.c["criteria"][0], "id": "fix.ac-2", "kind": "static",
                                   "requirement": "dependent result"})
        schedule_file = Path(self.schedule)
        slice_schedule = json.loads(schedule_file.read_text())
        slice_schedule["cross_slice_criteria"] = []
        slice_schedule["slices"][1]["contributions"][0]["criterion_id"] = "fix.ac-2"
        schedule_file.write_text(json.dumps(slice_schedule))
        self.c["slice_schedules"]["api"]["sha256"] = workflow.sha(self.schedule)
        self.c["pre_review_checks"]["api"].append({"id": "early.static", "kind": "static",
            "verification": "Inspect captured source"})
        check = dependency_check_code(self.run / "api/slices/a") if failed_check else "print('slice check passed')"
        self.prepare_run(check_code=check, gate_code="print('gate passed')",
                         checker=True, complete_inventory=True, full_repair_policy=True)
        code = dependency_host()
        anchor = 'bound=json.loads(prompt.splitlines()[1])\n'
        inspection = '''if prompt.startswith("Bound static inspection inputs"):
 ctx=json.JSONDecoder().raw_decode(prompt.split("Inputs (JSON):\\n",1)[1])[0]
 answer=json.dumps({"checks":[{"id":item["id"],"status":"passed","assertion":"captured source inspected","sites":["a.txt"],"reason":"inspected"} for item in ctx["checks"]]})
 for e in [{"type":"thread.started","thread_id":"static-inspector"},{"type":"item.completed","item":{"type":"agent_message","text":answer}},{"type":"turn.completed","usage":{}}]: print(json.dumps(e))
 sys.exit(0)
'''
        self.assertIn(anchor, code)
        self.executable.write_text(code.replace(anchor, anchor + inspection, 1))
        path = Path(__file__).resolve().parents[2] / "lib/autonomous_schedule.py"
        spec = importlib.util.spec_from_file_location("ship_test_plan_gap_static", path)
        schedule = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(schedule)
        selection, _, _, _, _, gate = schedule.slice_components()
        components = (selection, auto, slice_checks, slice_review, slice_accept, gate)
        coordinator = schedule.load("autonomous_slice_plan_gap")
        static = schedule.load("autonomous_static_checks")
        original_load = schedule.load

        def loaded(name):
            if name == "autonomous_slice_plan_gap":
                return SimpleNamespace(advance=lambda *args: coordinator.advance(*args, verify_models=False))
            if name == "autonomous_static_checks":
                def advance(*args, **kwargs):
                    kwargs["verify_models"] = False
                    return static.advance(*args, **kwargs)
                return SimpleNamespace(advance=advance)
            return original_load(name)

        args = (self.project, self.contract, "codex", str(self.executable))
        deadline = time.monotonic() + 3600
        with patch.object(schedule, "slice_components", return_value=components), \
                patch.object(schedule, "load", side_effect=loaded), \
                patch.object(auto.implementation.review, "ensure_models"), \
                patch.object(slice_review.repository_review, "ensure_models"), \
                patch.object(schedule.review, "ensure_models"), \
                patch.object(schedule.assessment.review, "ensure_models"):
            while time.monotonic() < deadline:
                result = schedule.step(*args)
                rows = workflow.history(self.run / "api/slices/b")
                if (rows and rows[-1][2].get("status") == "accepted"
                        and rows[-1][2].get("action") == "dependency-recheck"):
                    break
                if result["status"] in {"completed", "blocked"}:
                    break
                time.sleep(.1)
        events = workflow.history(self.run / "api/slices/b")
        if failed_check:
            self.assertTrue(any(event.get("action") == "gate-fix" for _, _, event in events), result)
            failures = [json.loads(path.read_text()) for path in (self.run / "api/slices/b/gate-failures").glob("*.json")]
            bound = next(record for record in failures if record.get("dependency_checkpoint"))
            static_paths = [Path(path) for path in bound["artifact_hashes"]
                            if "/static-checks/" in path and path.endswith("-evidence.json")]
            self.assertTrue(static_paths, bound)
            saved = static_paths[0].read_bytes()
            static_paths[0].write_text("{}")
            with self.assertRaises(ValueError):
                workflow.audit_slice_history(self.contract, "api", "b", strict=True)
            static_paths[0].write_bytes(saved)
            sibling = next(Path(path) for path in bound["artifact_hashes"]
                           if "/slices/a/state-" in path)
            saved_sibling = sibling.read_bytes()
            altered_sibling = json.loads(saved_sibling)
            altered_sibling["tampered"] = True
            sibling.write_text(json.dumps(altered_sibling))
            with self.assertRaises(ValueError):
                workflow.audit_slice_history(self.contract, "api", "b", strict=True)
            sibling.write_bytes(saved_sibling)
            self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])
            self.assertEqual("accepted", events[-1][2].get("status"), result)
            return
        self.assertEqual(("accepted", "dependency-recheck"),
                         (events[-1][2].get("status"), events[-1][2].get("action")), result)
        dependency = next(event for _, _, event in events if event.get("action") == "dependency-recheck")
        records = [json.loads(Path(path).read_text()) for path in dependency["pre_review_evidence_paths"]]
        evidence = next(record for record in records if record.get("kind") == "static")
        self.assertEqual(dependency["integration_path"], evidence["static_check_integration_checkpoint"]["path"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])
        checkpoint = Path(dependency["integration_path"])
        original = checkpoint.read_bytes()
        checkpoint.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "b", strict=True)
        checkpoint.write_bytes(original)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SlicedPlanGapStaticRealTests(name) for name in (
        "test_plan_gap_rechecks_static_evidence_at_dependency_checkpoint",
        "test_failed_dependency_recheck_seals_static_retry_evidence"))
