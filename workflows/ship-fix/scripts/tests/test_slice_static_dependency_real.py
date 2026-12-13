"""Exercise a source-bound static dependency recheck after slice integration."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from test_autonomous_slice_implementation import slice_static
from test_slice_repo_repair_real_dispatch import SliceRepoRealDispatchTests, gates, slice_checks, workflow


class SliceStaticDependencyRealTests(SliceRepoRealDispatchTests):
    def test_static_check_follows_the_authorized_dependency_checkpoint(self):
        self.static_dependency_test = True
        self.c["pre_review_checks"]["api"].append({"id": "early.static", "kind": "static",
                                                    "verification": "Inspect captured source"})
        role = self.project / ".codex/agents/plan-checker.toml"
        role.write_text('name = "plan-checker"\ndeveloper_instructions = "Inspect independently"\n')
        executable = self.project / "static-checker"
        executable.write_text('#!' + sys.executable + '\nimport json,sys\nprompt=sys.stdin.read()\n'
            'ctx=json.JSONDecoder().raw_decode(prompt.split("Inputs (JSON):\\n",1)[1])[0]\n'
            'answer=json.dumps({"checks":[{"id":item["id"],"status":"passed",'
            '"assertion":"captured source inspected","sites":["a.txt"],"reason":"inspected"}'
            ' for item in ctx["checks"]]})\n'
            'for e in [{"type":"thread.started","thread_id":"static-inspector"},'
            '{"type":"item.completed","item":{"type":"agent_message","text":answer}},'
            '{"type":"turn.completed","usage":{}}]: print(json.dumps(e))\n')
        executable.chmod(0o755)
        original_slice, original_repo = slice_checks.advance, gates.advance

        def slice_advance(project, contract, repo, slice_id, **kwargs):
            value = workflow.contract(str(contract))
            state_path = workflow.history(Path(contract).parent / repo / "slices" / slice_id, value)[-1][1]
            result = slice_static.before_slice_checks(Path(project), Path(contract), value, repo, slice_id,
                state_path, "codex", str(executable), verify_models=False, integration_path=kwargs.get("integration_path"))
            return result if result is not None else original_slice(project, contract, repo, slice_id, **kwargs)

        def repo_advance(project, contract, repo, **kwargs):
            value = workflow.contract(str(contract))
            if kwargs.get("kind", "gates") == "pre-review":
                events = workflow.history(Path(contract).parent / repo, value)
                state_hash = workflow.guarded_sha(events[-1][1], value)
                task = Path(contract).parent / "operations" / ("auto-pre-review-" + state_hash + "-gate-task.json")
                if not task.exists():
                    result = slice_static.advance(Path(project), Path(contract), repo, "codex", str(executable),
                                                  stage="pre-review", verify_models=False)
                    if result.get("status") != "observed":
                        return result
            return original_repo(project, contract, repo, **kwargs)

        with patch.object(slice_checks, "advance", side_effect=slice_advance), patch.object(gates, "advance", side_effect=repo_advance):
            self.exercise_repo_recovery()
        events = workflow.history(self.run / "api/slices/b")
        dependency = next(event for _, _, event in events if event.get("action") == "dependency-recheck")
        paths = dependency["pre_review_evidence_paths"]
        evidence = next(json.loads(Path(path).read_text()) for path in paths
                        if json.loads(Path(path).read_text()).get("kind") == "static")
        self.assertEqual(dependency["integration_path"], evidence["static_check_integration_checkpoint"]["path"])
        self.assertEqual("valid", workflow.audit_slice_history(self.contract, "api", "b", strict=True)["status"])
        checkpoint = Path(dependency["integration_path"])
        original = checkpoint.read_bytes()
        checkpoint.write_text('{}')
        with self.assertRaises(ValueError):
            workflow.audit_slice_history(self.contract, "api", "b", strict=True)
        checkpoint.write_bytes(original)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite([SliceStaticDependencyRealTests("test_static_check_follows_the_authorized_dependency_checkpoint")])
