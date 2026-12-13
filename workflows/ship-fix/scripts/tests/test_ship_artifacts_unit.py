"""Evidence construction decisions without a Git checkout or artifact files."""

import importlib.util
from pathlib import Path
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "ship_artifacts.py"
spec = importlib.util.spec_from_file_location("artifacts_unit", SCRIPT)
artifacts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(artifacts)


class ArtifactUnitTests(unittest.TestCase):
    def test_all_declared_command_claims_must_match_the_actual_run(self):
        contract = {"criteria": [{"id": "one", "kind": "empirical", "argv": ["first"]},
                                  {"id": "two", "kind": "empirical", "argv": ["second"]}],
                    "pre_review_checks": {"api": []}, "preflight_checks": {"api": []},
                    "required_gates": {"api": []}}
        run = {"command": "first", "exit_code": 0, "before_manifest": "/before", "after_manifest": "/after",
               "log": "/log"}
        with self.assertRaisesRegex(ValueError, "command differs"):
            artifacts.evidence_input(contract, "api", run, [("one", "first checked"), ("two", "second checked")],
                                     "fixture", "case")

    def test_evidence_input_comes_from_contract_and_rejects_substitution(self):
        contract = {
            "criteria": [{"id": "c1", "kind": "empirical", "mandatory": True, "repos": ["repo"],
                          "requirement": "r", "source": "s", "verification": "v",
                          "environment": "scratch", "data_scope": "fixture"}],
            "pre_review_checks": {"repo": [{"id": "c1-check", "kind": "empirical",
                                            "argv": ["python3", "-c", "print('check')"], "verification": "v"}]},
        }
        good = {"name": "r2", "command": "python3 -c \"print('check')\"", "exit_code": 0,
                "before_manifest": "b", "after_manifest": "a", "log": "l"}
        body = artifacts.evidence_input(contract, "repo", good, [("c1", "passes")], "ignored", "ignored")
        self.assertEqual(body["environment"], "scratch")
        self.assertEqual(body["data_scope"], "fixture")
        self.assertEqual(body["kind"], "empirical")
        self.assertEqual(body["status"], "passed")
        swapped = dict(good, command="python3 -c 'pass'")
        with self.assertRaises(ValueError):
            artifacts.evidence_input(contract, "repo", swapped, [("c1-check", "passes")], "e", "d")
