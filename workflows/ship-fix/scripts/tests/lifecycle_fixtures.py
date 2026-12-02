"""Shared lifecycle fixtures for repository, slice and amendment scenarios."""

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from lifecycle_context import SCRIPT, state, workflow
from partial_repair_fixtures import PartialRepairFixture
from replacement_fixtures import ReplacementFixture


class LifecycleFixture(ReplacementFixture, PartialRepairFixture):


    def setUp(self, run_directory="run-1"):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["SHIP_TEST_TMPDIR"], prefix="workflow-v2-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.source = self.repo / "source.txt"
        self.source.write_text("before\n")
        self.run = self.root / run_directory
        self.run.mkdir(parents=True)
        self.scope = self.save("scope.json", ["source.txt"])
        self.initial = self.capture("initial.json")
        self.counter = 0
        self.base = self.run / "api/baselines"
        state.baseline(self.repo, self.base, "source.txt")
        self.c = {
            "schema_version": 2, "workflow": "fix", "run_id": "run-1", "repos": ["api"],
            "repo_paths": {"api": str(self.repo)}, "criteria": [
                {"id": "fix.ac-1", "kind": "empirical", "mandatory": True, "repos": ["api"],
                 "requirement": "return correct result", "source": "original brief",
                 "verification": "assert observable output", "environment": "fixture", "data_scope": "null"}],
            "required_gates": {"api": [{"id": "gate.tests", "kind": "empirical", "command": "fixture tests",
                                         "verification": "tests pass"}]},
            "pre_review_checks": {"api": [{"id": "early.tests", "kind": "empirical", "command": "targeted tests",
                                           "verification": "targeted tests pass"}]},
            "preflight_checks": {"api": [{"id": "env.runtime", "kind": "static", "verification": "safe mount"}]},
            "required_passes": {"api": ["logic", "wiring"]}, "prerequisites": [], "cross_repo_contracts": [],
            "acceptance": {"original_scenario": "null input", "expected_behavior": "correct output",
                           "non_goals": "no unrelated changes", "mode": "improvement", "criterion_ids": ["fix.ac-1"]},
        }
        self.contract = self.save("contract.json", self.c)

    def save(self, name, data):
        path = self.run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return str(path)

    def capture(self, name):
        return self.save(name, state.capture(self.repo, ["source.txt"]))

    def artifact(self, **kwargs):
        return {"schema_version": 2, "run_id": self.run.name, "repo": "api", **kwargs}

    def evidence(self, identifier, kind="empirical", status="passed", source=None, producer="orchestrator"):
        self.counter += 1
        source = source or self.capture(f"proof-{self.counter}-source.json")
        log = self.run / f"proof-{self.counter}.log"
        log.write_text("assert expected output\n")
        cmd = {"gate.tests": "fixture tests", "early.tests": "targeted tests"}.get(identifier, "acceptance test")
        record = self.artifact(
            criterion_id=identifier, claims=[{"id": identifier, "assertion": "observable output checked"}],
            kind=kind, producer=producer, status=status, command=cmd, assertion="runtime mount inspected", scenario="null input",
            exit_code=0 if status == "passed" else 1, environment="fixture", data_scope="null",
            before_manifest=source, after_manifest=source, artifact_paths=[str(log)],
            artifact_hashes=workflow.seal_files([source, str(log)]), reason="fixture failed" if status != "passed" else "")
        return self.save(f"proof-{self.counter}.json", record)

    def move(self, status, **kwargs):
        events = workflow.history(self.run / "api")
        self.counter += 1
        request = self.save(f"request-{self.counter}.json", {
            "status": status, "source_manifest": self.capture(f"source-{self.counter}.json"),
            "scope_path": self.scope, "baseline_dir": str(self.base), **kwargs})
        out = self.run / "api" / f"state-{len(events)+1}.json"
        return workflow.transition(self.contract, "api", request, str(out))

    def ready(self):
        self.move("initialized")
        proof = self.evidence("env.runtime", "static")
        pre = self.save("preflight.json", self.artifact(status="passed", evidence_paths=[proof]))
        self.move("ready", preflight_path=pre)

    def implement(self):
        self.source.write_text("after\n")
        matrix = self.save("matrix.json", self.artifact(criteria=[{
            "criterion_id": "fix.ac-1", "implementation": "source.txt", "assertion": "null returns expected value",
            "status": "unverified", "reason": "independent acceptance pending", "evidence_paths": []}]))
        identity = {"original_agent_id": "original-1"} if self.c.get("telemetry_policy") else {}
        self.move("implemented", matrix_path=matrix, **identity)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])

    def review(self, findings=None, dispositions=None):
        n = len([e for e in workflow.history(self.run / "api")
                 if e[2]["status"] in {"needs-fix", "reviewed"}
                 and not e[2].get("budget_grant_applied") and not e[2].get("deferral_applied")]) + 1
        current = state.capture(self.repo, ["source.txt"])
        result = self.artifact(repo="api", round=n, source_fingerprint=current["fingerprint"], accepted=True,
            coverage={"read": ["source.txt"], "skipped": [], "mandatory_passes": [
                {"id": "logic", "status": "inspected", "reason": "checked branches", "sites": ["source.txt"]},
                {"id": "wiring", "status": "not-applicable", "reason": "no constructors", "sites": []}]},
            findings=findings or [], dispositions=dispositions or [])
        return self.save(f"round-{n}-findings.json", result)

    def verify(self):
        self.move("reviewed", review_path=self.review())
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("assessment.json", self.artifact(producer="orchestrator", requirements_match=True,
            criteria=[{"criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                       "reason": "the assertion exercises the original null scenario",
                       "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)

    def add_second_repo(self, name="web"):
        other = self.root / name
        other.mkdir()
        self.c["repos"].append(name)
        self.c["repo_paths"][name] = str(other)
        for group in ("required_gates", "pre_review_checks", "preflight_checks"):
            self.c[group][name] = copy.deepcopy(self.c[group]["api"])
        self.c["required_passes"][name] = ["logic"]
        self.contract = self.save("contract.json", self.c)

    def batch_entry(self, name, identifier, repo="api"):
        source = self.capture(f"batch-{name}-source.json")
        log = self.run / f"batch-{name}.log"
        log.write_text("assert observable output\n")
        return {"repo": repo, "out": str(self.run / f"batch-{name}-record.json"),
                "claim_id": identifier, "claim_assertion": "observable output checked",
                "kind": "empirical", "producer": "orchestrator", "status": "passed",
                "command": "acceptance test", "exit_code": 0, "assertion": "runtime inspected",
                "environment": "fixture", "data_scope": "null",
                "before_manifest": source, "after_manifest": source,
                "artifact_paths": [str(log)]}

    def slice_item(self, identifier, scope, **kwargs):
        item = {"id": identifier, "title": identifier, "contributions": [{"criterion_id": "fix.ac-1", "part": "part"}],
                "write_scope": scope, "depends_on": [], "interfaces": [], "targeted_checks": [],
                "resources": [], "parallel_allowed": True}
        item.update(kwargs)
        return item

    def schedule(self, items, cross=None, **kwargs):
        data = {"schema_version": 2, "run_id": "run-1", "repo": "api", "approved": True, "approved_by": "user",
                "approved_at": "2026-10-16T00:00:00Z", "slices": items, "cross_slice_criteria": cross or [],
                **kwargs}
        path = self.save("slices-approved.json", data)
        self.c["slice_schedules"] = {"api": {"path": path, "sha256": workflow.sha(path)}}
        self.save("contract.json", self.c)
        return path


    def new_budget_run(self, run_id, *, predecessor=None, run_group=None):
        self.run = (run_group or self.root) / run_id
        self.run.mkdir(parents=True)
        self.scope = self.save("scope.json", ["source.txt"])
        self.initial = self.capture("initial.json")
        self.base = self.run / "api/baselines"
        state.baseline(self.repo, self.base, "source.txt")
        self.counter = 0
        self.c = copy.deepcopy(self.c)
        self.c.update(run_id=run_id)
        self.c.pop("successor_scopes", None)
        self.c.pop("budget_continuity", None)
        if predecessor:
            audit = workflow.validate_history(predecessor, "api")
            decision = self.save("decision.json", {"reason": "Continue approved work"})
            item = {"repo": "api", "work_item": "work-1", "approved_by": "user",
                    "user_authorization": "Continue approved work", "reason": "Continue the same work",
                    "approved_at": "2026-01-01T00:00:00Z", "decision_path": decision,
                    "decision_sha256": workflow.sha(decision), "source_contract_path": predecessor,
                    "source_contract_sha256": workflow.sha(predecessor), "source_state_path": audit["state_path"],
                    "source_state_sha256": audit["state_sha256"], "source_history_sha256": audit["history_sha256"],
                    "used_passes": 0, "effective_limit": 3}
            self.c["budget_continuity"] = [item]
            self.c["successor_scopes"] = [{"repo": "api", "work_item": "work-1"}]
        self.contract = self.save("contract.json", self.c)

    def record_gate_fix(self):
        self.move("reviewed", review_path=self.review())
        failed = self.evidence("gate.tests", status="failed")
        self.source.write_text(f"gate repair in {self.run.name} at {self.counter}\n")
        event = self.move("edited-unverified", action="gate-fix", gate_failure_path=failed, gate_fix_count=0)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        return event

    def record_budget_source(self):
        self.ready()
        self.implement()
        self.record_gate_fix()
        for index in range(3):
            self.move("reviewed", review_path=self.review())
            self.source.write_text(f"acceptance repair {index}")
            self.move("edited-unverified", action="plan-gap")
            self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        audit = workflow.validate_history(self.contract, "api")
        return {"run_id": self.run.name, "contract_path": self.contract, "contract_sha256": workflow.sha(self.contract),
                "state_path": audit["state_path"], "state_sha256": audit["state_sha256"],
                "used_passes": audit["review_fix_count"], "effective_limit": audit["review_fix_limit"]}

    def apply_historical_plan_gap_grant(self, source):
        self.ready()
        self.implement()
        review_path = self.review()
        self.move("reviewed", review_path=review_path)
        previous = workflow.history(self.run / "api")[-1][1]
        grant = self.save("budget-grants/carry.json", self.artifact(
            workflow="fix", contract_sha256=workflow.sha(self.contract), additional_passes=1, purpose="plan-gap",
            reason="Carry audited historical usage", approved_by="user", user_authorization="Approve one pass",
            approval_question="Approve one pass?", approved_at=datetime.now(timezone.utc).isoformat(),
            previous_state_path=str(previous), previous_state_sha256=workflow.sha(previous), review_path=review_path,
            review_sha256=workflow.sha(review_path), review_round=1, criterion_ids=["fix.ac-1"],
            historical_used_passes=source["used_passes"], historical_budget_sources=[source]))
        self.move("reviewed", budget_grant_path=grant)

    def assert_gate_budget(self, historical, current):
        expected = {"limit": 2, "historical_used_attempts": historical, "current_used_attempts": current,
                    "cumulative_used_attempts": historical + current,
                    "remaining_attempts": max(0, 2 - historical - current)}
        status = workflow.review_budget_status(self.contract, "api")
        self.assertEqual(expected, status["gate_fix_budget"])
        self.assertEqual(expected, workflow.digest(self.contract, "api")["gate_fix_budget"])
        self.assertEqual(expected, workflow.digest_all_repos(self.contract)["repos"]["api"]["gate_fix_budget"])
        self.assertEqual(expected, workflow.validate_history(self.contract, "api")["gate_fix_budget"])
        self.assertEqual(3, status["limit"])
        return expected

    def assert_gate_fix_exhausted(self):
        self.move("reviewed", review_path=self.review())
        failed = self.evidence("gate.tests", status="failed")
        with self.assertRaisesRegex(ValueError, "Gate-fix budget exhausted"):
            workflow.phase_from_flags(self.contract, str(self.run / "telemetry/repair-start.json"),
                                      phase_id="repair", phase="gate-fix", event="phase-start", repo="api")
        source = self.source.read_text()
        self.source.write_text("refused gate repair\n")
        with self.assertRaisesRegex(ValueError, "Gate-fix budget exhausted"):
            self.move("edited-unverified", action="gate-fix", gate_failure_path=failed, gate_fix_count=0)
        self.source.write_text(source)

    def verify_budget_run(self):
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("assessment.json", self.artifact(
            producer="orchestrator", requirements_match=True, criteria=[{
                "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                "reason": "the acceptance assertion passed", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)

    def declare_store(self, directory):
        directory.mkdir()
        info = directory.stat()
        self.c["external_stores"] = {"data": {"path": str(directory), "device": info.st_dev, "inode": info.st_ino}}

    def external_delivery(self):
        directory = self.root.resolve() / "store"
        self.declare_store(directory)
        path = directory / "output.bin"
        self.c["deliverables"] = {"api": [{"id": "output", "path": str(path), "store": "data",
                                              "criterion_ids": ["fix.ac-1"], "required_at": {"scope": "repo"}}]}
        self.save("contract.json", self.c)
        return path

    def enable_policy(self):
        self.c["telemetry_policy"] = {"repair_phase_required": True}
        self.save("contract.json", self.c)

    def repair_pair(self, identifier="repair-1", action="plan-gap", status="passed", start_changes=None,
                    end_changes=None, close=True):
        from datetime import datetime, timezone
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        record = {"run_id": "run-1", "workflow": "fix", "repo": "api", "phase_id": identifier,
                  "phase": "gate-fix" if action == "gate-fix" else "review-fix", "action": action,
                  "agent_id": "original-1", "event": "phase-start",
                  "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path),
                  "at": datetime.now(timezone.utc).isoformat()}
        if action == "gate-fix":
            record["attempt"] = previous["gate_fix_count"] + 1
        else:
            record["round"] = previous["latest_review_round"]
        record.update(start_changes or {})
        start = self.run / f"telemetry/{identifier}-start.json"
        record.update(schema_version=2, session_id="")
        state.write_once(start, record)
        if close:
            record.update(event="phase-end", status=status, at=datetime.now(timezone.utc).isoformat())
            record.update(end_changes or {})
            record["start_sha256"] = workflow.sha(start)
            state.write_once(self.run / f"telemetry/{identifier}-end.json", record)
        return identifier

    def policy_reviewed(self):
        self.enable_policy()
        self.ready()
        self.implement()
        self.move("reviewed", review_path=self.review())
