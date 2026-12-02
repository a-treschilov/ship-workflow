"""Shared lifecycle fixtures for repository, slice and amendment scenarios."""

import copy
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ship_state.py"
spec = importlib.util.spec_from_file_location("workflow", SCRIPT.with_name("ship_workflow.py"))
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)
state = workflow.state


class LifecycleFixture:
    def legacy_replacement(self, *, outside_scope=False, overlap=False, unauthorized=False, coverage_gap=False,
                           settlement_writer=False):
        if shutil.which("ssh-keygen") is None:
            self.skipTest("legacy host provenance verification requires ssh-keygen")
        key = self.root / "recorder-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        signers = self.root / "allowed-signers"
        signers.write_text("host-recorder " + key.with_suffix(".pub").read_text())
        group = self.root / "plans/.fix-runs"
        self.new_budget_run("predecessor", run_group=group)
        self.c["budget_work_items"] = {"api": "work-1"}
        self.c["author_rotation"] = "capsule"
        self.policy_reviewed()
        predecessor = Path(self.contract)
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        initial = state.load(previous["source_manifest"])
        failure = self.evidence("gate.tests", status="failed")
        missing_launch = ("launch", "failed", "not-started", None)
        partial = ("partial", "failed", "unfinished", "actual-new-author")
        continuation = ("resume", "blocked", "unfinished", "original-1")
        final = ("submit", "passed", "submitted", "original-1")
        (self.run / "telemetry").mkdir(exist_ok=True)
        attempts = []
        prior_boundaries = {}
        last_end = previous["at"]
        current_author = "original-1"
        for identifier, status, outcome, author in (missing_launch, partial, continuation, final):
            now = lambda: workflow.datetime.now(workflow.timezone.utc).isoformat()
            start = self.run / "telemetry" / f"{identifier}-start.json"
            end = self.run / "telemetry" / f"{identifier}-end.json"
            common = {"schema_version": 2, "run_id": "predecessor", "workflow": "fix", "repo": "api",
                      "phase_id": identifier, "phase": "gate-fix", "action": "gate-fix",
                      "previous_state_path": str(previous_path), "previous_state_sha256": workflow.sha(previous_path),
                      "attempt": 1, "agent_id": "original-1", "session_id": "host-session"}
            start.write_text(json.dumps({**common, "event": "phase-start", "at": now(),
                                         "prior_repair_boundaries": prior_boundaries.copy()}))
            before_at = now()
            before = state.capture(self.repo, previous["scope"], previous["excludes"])
            handoff = {}
            if author and author != current_author and not (unauthorized and identifier == "partial"):
                handoff_manifest = self.save(f"observations/handoff-{identifier}.manifest.json", before)
                capsule = self.save(f"observations/handoff-{identifier}.json", {
                    "schema_version": 2, "run_id": "predecessor", "repo": "api", "written_by": current_author,
                    "manifest_path": handoff_manifest, "source_fingerprint": before["fingerprint"]})
                handoff = {"author_handoff": {"from_agent_id": current_author, "to_agent_id": author,
                                              "capsule_path": capsule, "capsule_sha256": workflow.sha(capsule),
                                              "manifest_sha256": workflow.sha(handoff_manifest)}}
                current_author = author
            writes = []
            if identifier == "partial":
                self.source.write_text("Gate repair made by the actual new author\n")
                writes.append({"path": self.source.name, "before": before["files"][self.source.name],
                               "after": state.file_state(self.source), "at": now(),
                               "author": author, "dispatch_id": identifier})
                if outside_scope:
                    scratch = self.repo / "unowned.txt"
                    scratch.write_text("temporary unowned change")
                    state_written = state.file_state(scratch)
                    scratch.unlink()
                    writes.extend([{**writes[-1], "path": scratch.name, "at": now(),
                                    "before": None, "after": state_written},
                                   {**writes[-1], "path": scratch.name, "at": now(),
                                    "before": state_written, "after": None}])
            after = state.capture(self.repo, previous["scope"], previous["excludes"])
            after_at = now()
            end_at = now()
            coverage_from = previous["at"] if identifier in ("launch", "partial") else last_end
            if coverage_gap and identifier == "partial":
                coverage_from = before_at
            start_hash = workflow.sha(start)
            journal = Path(self.save(f"observations/{identifier}.json", {
                "kind": "ship-host-repair-observation-v1", "schema_version": 2, "run_id": "predecessor",
                "repo": "api", "phase_id": identifier, "phase_status": status, "start_sha256": start_hash,
                "recorder": "host-recorder",
                "previous_state_sha256": workflow.sha(previous_path), "actual_author": author, "dispatch_id": identifier,
                "session_id": "host-session", "repair_id": "failed-launch" if identifier == "launch" else "repair-1",
                "resumes_dispatch_id": attempts[-1]["phase_id"] if len(attempts) > 1 else None,
                "outcome": outcome, "before": before, "after": after, "writes": writes,
                "before_at": before_at, "after_at": after_at, "complete_write_coverage": True,
                "coverage_from": coverage_from, "coverage_through": end_at, **handoff}))
            subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "ship-workflow-legacy-repair",
                            str(journal)], capture_output=True, check=True)
            signature = journal.with_suffix(".json.sig")
            end.write_text(json.dumps({**common, "event": "phase-end", "at": end_at, "status": status,
                                       "end_reason": "api-error" if status == "failed" else "done",
                                       "checkpoint_path": str(journal), "checkpoint_sha256": workflow.sha(journal),
                                       "start_sha256": start_hash}))
            attempts.append({"phase_id": identifier, "start_sha256": start_hash,
                             "end_sha256": workflow.sha(end),
                             "host_observation": {"path": str(journal), "sha256": workflow.sha(journal),
                                                  "signature_path": str(signature),
                                                  "signature_sha256": workflow.sha(signature)}})
            prior_boundaries.update({str(start): start_hash, str(end): workflow.sha(end)})
            last_end = end_at
            if outcome == "not-started":
                self.assertEqual(initial, before)
                self.assertEqual(before, after)
                if overlap:
                    overlapping_start, overlapping_end = (self.run / "telemetry" / f"other-{part}.json"
                                                           for part in ("start", "end"))
                    work_identity = {"schema_version": 2, "run_id": "predecessor", "workflow": "fix",
                                     "repo": "api", "phase": "implement", "phase_id": "other"}
                    overlapping_start.write_text(json.dumps({**work_identity, "event": "phase-start",
                                                             "at": before_at}))
                    overlapping_end.write_text(json.dumps({**work_identity, "event": "phase-end", "at": after_at,
                                                           "status": "failed",
                                                           "start_sha256": workflow.sha(overlapping_start)}))
            elif identifier == "resume":
                self.assertEqual(before, after)
        if settlement_writer:
            common = {"schema_version": 2, "run_id": "predecessor", "workflow": "fix",
                      "repo": "api", "phase": "implement", "phase_id": "late-writer"}
            late_start = self.run / "telemetry/late-writer-start.json"
            late_end = self.run / "telemetry/late-writer-end.json"
            late_start.write_text(json.dumps({**common, "event": "phase-start", "at": now()}))
            late_end.write_text(json.dumps({**common, "event": "phase-end", "at": now(),
                                           "status": "failed", "start_sha256": workflow.sha(late_start)}))
        self.move("edited-unverified", action="gate-fix", repair_phase_id="submit",
                  gate_failure_path=failure)
        accounted_path, accounted = workflow.history(self.run / "api")[-1][1:]
        settlement = Path(self.save("observations/settlement.json", {
            "kind": "ship-host-repair-settlement-v1", "schema_version": 2, "run_id": "predecessor",
            "repo": "api", "repair_id": "repair-1", "dispatch_id": "submit", "phase_id": "submit",
            "recorder": "host-recorder", "end_sha256": attempts[-1]["end_sha256"],
            "state_sha256": workflow.sha(accounted_path), "source_fingerprint": accounted["source_fingerprint"],
            "coverage_from": last_end, "coverage_through": accounted["at"], "complete_write_coverage": True,
            "writes": []}))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "ship-workflow-legacy-repair",
                        str(settlement)], capture_output=True, check=True)
        settlement_signature = settlement.with_suffix(".json.sig")
        self.move("blocked", reason="Repair needs fresh verification")
        latest_path = workflow.history(self.run / "api")[-1][1]

        def reference(path):
            return {"path": str(path), "sha256": workflow.sha(path)}

        def approval(path):
            return {**reference(path), "allowed_signers": reference(signers)}

        common = {"kind": "ship-legacy-repair-recovery-v1", "schema_version": 2,
                  "run_id": "predecessor", "repo": "api", "action": "gate-fix",
                  "contract_path": str(predecessor), "contract_sha256": workflow.sha(predecessor),
                  "latest_state": reference(latest_path), "anchor": reference(previous_path)}
        self.new_budget_run("setup", predecessor=str(predecessor), run_group=group)
        setup = self.contract
        self.save("run.json", {"schema_version": 2, "run_id": "setup", "workflow": "fix", "repos": ["api"]})
        state.validate_run(setup, "setup", workflow)
        self.new_budget_run("successor", predecessor=str(predecessor), run_group=group)
        self.save("run.json", {"schema_version": 2, "run_id": "successor", "workflow": "fix", "repos": ["api"]})
        draft = self.save("inputs/replacement-contract.json", self.c)
        Path(self.contract).unlink()
        recovered = {**common, "repair_id": "repair-1", "accounted_state": reference(accounted_path),
                     "attempts": attempts[1:], "settlement_observation": {
                         **reference(settlement), "signature_path": str(settlement_signature),
                         "signature_sha256": workflow.sha(settlement_signature)}}
        no_launch = {**common, "repair_id": "failed-launch", "attempts": [attempts[0]]}
        no_launch_path = Path(self.save("inputs/no-launch.json", no_launch))
        recovery_path = Path(self.save("inputs/legacy-repair.json", recovered))
        evidence = (approval(no_launch_path), approval(recovery_path))
        reservation = predecessor.parent / "api/successor-reservation.json"

        def check(approvals=evidence):
            return workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(), check=True,
                                          legacy_recovery=approvals)

        if outside_scope or overlap or unauthorized or coverage_gap or settlement_writer:
            blocked = check()
            self.assertEqual("blocked", blocked["status"])
            expected = next(message for condition, message in (
                (outside_scope, "observed write outside approved scope"),
                (overlap, "overlaps legacy repair"),
                (unauthorized, "lacks an authorized capsule handoff"),
                (coverage_gap, "does not cover the entire repair phase"),
                (settlement_writer, "late-writer overlaps legacy repair")) if condition)
            self.assertTrue(any(expected in issue["message"] for issue in blocked["blockers"]), blocked)
            self.assertFalse(reservation.exists())
            return
        blocked = check(())
        self.assertEqual({"launch", "partial", "resume"},
                         {issue["phase_id"] for issue in blocked["blockers"] if "phase_id" in issue})
        fabricated = Path(self.save("inputs/fabricated.json", state.load(attempts[1]["host_observation"]["path"])))
        fabricated_observation = {**attempts[1], "host_observation":
                                  {**attempts[1]["host_observation"], **reference(fabricated)}}
        wrong_signature = {**attempts[1], "host_observation": {
            **attempts[1]["host_observation"],
            **{field: attempts[-1]["host_observation"][field] for field in ("signature_path", "signature_sha256")}}}
        for label, invalid in (
            ("latest state", {**recovered, "latest_state": reference(previous_path)}),
            ("end bytes", {**recovered, "attempts": [{**attempts[1], "end_sha256": "0" * 64}, *attempts[2:]]}),
            ("invented observation", {**recovered, "attempts": [fabricated_observation, *attempts[2:]]}),
            ("wrong host signature", {**recovered, "attempts": [wrong_signature, *attempts[2:]]}),
            ("foreign observation", {**recovered, "attempts": [
                {**attempts[1], "host_observation": attempts[2]["host_observation"]}, *attempts[2:]]}),
            ("missing prior writes", {**recovered, "attempts": attempts[2:]}),
            ("missing continuation", {**recovered, "attempts": [attempts[1], attempts[3]]}),
            ("completed repair", {**recovered, "attempts": [attempts[3], *attempts[2:]]}),
            ("no charged event", {**recovered, "accounted_state": None}),
            ("no charged-state coverage", {**recovered, "settlement_observation": None}),
        ):
            recovery_path.write_text(json.dumps(invalid))
            with self.subTest(case=label):
                rejected = check((evidence[0], approval(recovery_path)))
                self.assertEqual("blocked", rejected["status"])
                self.assertIn("legacy_repair_recovery", {issue.get("check") for issue in rejected["blockers"]})
                self.assertFalse(reservation.exists())
        recovery_path.write_text(json.dumps(recovered) + "\n")
        with self.assertRaisesRegex(ValueError, "evidence SHA-256 mismatch"):
            workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(), legacy_recovery=evidence)
        evidence = (evidence[0], approval(recovery_path))
        ready = check(evidence)
        self.assertEqual("ready", ready["status"], ready)
        self.assertEqual(1, ready["budgets"]["api"]["gate_fix_budget"]["historical_used_attempts"])
        self.assertFalse(reservation.exists())
        workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(), legacy_recovery=evidence,
                               expected_check=ready["check_sha256"])
        self.assertEqual({entry["path"]: entry["sha256"] for entry in evidence},
                         state.load(reservation)["legacy_repair_recovery"])
        state.validate_run(self.contract, "successor", workflow)
        recovery_path.write_text("{}")
        with self.assertRaisesRegex(ValueError, "evidence SHA-256 mismatch"):
            workflow.contract(self.contract)

    def replacement_after_gate_repairs(self, extra_success=False):
        group = self.root / "plans/.fix-runs"
        self.new_budget_run("predecessor", run_group=group)
        self.c["budget_work_items"] = {"api": "work-1"}
        self.policy_reviewed()
        predecessor = self.contract
        previous_path, previous = workflow.history(self.run / "api")[-1][1:]
        failure = self.evidence("gate.tests", status="failed")
        for number, status in enumerate(("failed", "blocked", "passed"), 1):
            identifier = f"gate-repair-{number}"
            binding = {"phase_id": identifier, "phase": "gate-fix", "action": "gate-fix", "repo": "api",
                       "agent_id": "original-1", "previous_state_path": str(previous_path),
                       "previous_state_sha256": workflow.sha(previous_path),
                       "attempt": previous["gate_fix_count"] + 1, "session_id": "fixture"}
            start = self.run / f"telemetry/{identifier}-start.json"
            end = self.run / f"telemetry/{identifier}-end.json"
            workflow.phase_from_flags(predecessor, str(start), event="phase-start", **binding)
            if status == "passed":
                self.source.write_text("gate repair\n")
            workflow.phase_from_flags(predecessor, str(end), event="phase-end", status=status,
                                      end_reason={"failed": "api-error", "blocked": "unknown",
                                                  "passed": "done"}[status], **binding)
        if extra_success:
            extra = {**binding, "phase_id": "extra-success"}
            workflow.phase_from_flags(predecessor, str(self.run / "telemetry/extra-success-start.json"),
                                      event="phase-start", **extra)
            workflow.phase_from_flags(predecessor, str(self.run / "telemetry/extra-success-end.json"),
                                      event="phase-end", status="passed", **extra)
        self.move("edited-unverified", action="gate-fix", repair_phase_id=identifier, gate_failure_path=failure)
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        audit = workflow.validate_history(predecessor, "api")
        self.assertEqual(1, audit["gate_fix_budget"]["current_used_attempts"])
        self.new_budget_run("setup", predecessor=predecessor, run_group=group)
        setup = self.contract
        self.save("run.json", {"schema_version": 2, "run_id": "setup", "workflow": "fix", "repos": ["api"]})
        state.validate_run(setup, "setup", workflow)
        self.new_budget_run("successor", predecessor=predecessor, run_group=group)
        self.save("run.json", {"schema_version": 2, "run_id": "successor", "workflow": "fix", "repos": ["api"]})
        draft = self.save("inputs/replacement-contract.json", self.c)
        Path(self.contract).unlink()
        if extra_success:
            with self.assertRaisesRegex(ValueError, "repair phase extra-success is missing from lifecycle history"):
                workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=())
            self.assertFalse((Path(predecessor).parent / "api/successor-reservation.json").exists())
            return
        setup_work = Path(setup).parent / "state-99.json"
        open_end = Path(predecessor).parent / "telemetry/gate-repair-1-end.json"
        saved_end = open_end.read_bytes()
        setup_work.write_text("{}")
        open_end.unlink()
        blocked = workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(), check=True)
        self.assertEqual("blocked", blocked["status"])
        self.assertIn("original_setup", {item.get("check") for item in blocked["blockers"]})
        self.assertIn("gate-repair-1", {item.get("phase_id") for item in blocked["blockers"]})
        self.assertIn("publication and reservations", blocked["unverified"])
        setup_work.unlink()
        open_end.write_bytes(saved_end)
        with patch.object(workflow, "validate_history", wraps=workflow.validate_history) as audits:
            checked = workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(), check=True)
        predecessor_audits = [call for call in audits.call_args_list
                              if Path(call.args[0]).resolve() == Path(predecessor).resolve()]
        self.assertLessEqual(len(predecessor_audits), 2)
        self.assertEqual("ready", checked["status"])
        self.assertEqual(1, checked["budgets"]["api"]["gate_fix_budget"]["historical_used_attempts"])
        sealed = next(Path(path) for path in previous["artifact_hashes"] if path.endswith(".log"))
        original_sealed = sealed.read_bytes()
        validate_stores = workflow.validate_store_roots
        def mutate_seal_after_audit(value):
            validate_stores(value)
            sealed.write_bytes(original_sealed + b" changed")
        with patch.object(workflow, "validate_store_roots", side_effect=mutate_seal_after_audit):
            with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
                workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=())
        sealed.write_bytes(original_sealed)
        reservation = Path(predecessor).parent / "api/successor-reservation.json"
        captured = {}
        publish = workflow.publish_once
        def capture_reservation(path, payload, value, **kwargs):
            if path.resolve() == reservation.resolve():
                captured["payload"] = payload
                raise OSError("stop before reservation")
            publish(path, payload, value, **kwargs)
        with patch.object(workflow, "publish_once", side_effect=capture_reservation):
            with self.assertRaisesRegex(OSError, "stop before reservation"):
                workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(),
                                       expected_check=checked["check_sha256"])
        journal = Path(draft).parent / "setup-replacement-transaction.json"
        journal.unlink()
        reservation.write_bytes(captured["payload"])
        with self.assertRaisesRegex(ValueError, "checked inputs changed"):
            workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=(),
                                   expected_check=checked["check_sha256"])
        self.assertFalse(journal.exists())
        reservation.unlink()
        boundary = Path(predecessor).parent / "telemetry/gate-repair-1-end.json"
        boundary_bytes = boundary.read_bytes()
        read_bytes = workflow.guarded_bytes
        changed = False
        def change_boundary_after_read(path, value):
            nonlocal changed
            data = read_bytes(path, value)
            if Path(path).resolve() == boundary.resolve() and not changed:
                changed = True
                boundary.write_bytes(data + b" ")
            return data
        with patch.object(workflow, "guarded_bytes", side_effect=change_boundary_after_read):
            with self.assertRaisesRegex(ValueError, "telemetry changed while reading"):
                workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=())
        boundary.write_bytes(boundary_bytes)
        original = {path: path.read_bytes() for path in Path(predecessor).parent.rglob("*") if path.is_file()}
        start_path = Path(predecessor).parent / "telemetry/gate-repair-1-start.json"
        end_path = Path(predecessor).parent / "telemetry/gate-repair-1-end.json"
        for path, changes in ((start_path, None), (end_path, None),
                              (end_path, {"start_sha256": "0" * 64}),
                              (end_path, {"at": "2000-01-01T00:00:00Z"}),
                              (start_path, {"previous_state_sha256": "0" * 64}),
                              (start_path, {"run_id": "foreign"}),
                              (start_path, {"attempt": 9})):
            saved = path.read_bytes()
            if changes is None:
                path.unlink()
            else:
                path.write_text(json.dumps({**json.loads(saved), **changes}))
            with self.subTest(path=path.name, changes=changes), self.assertRaises((ValueError, OSError)):
                workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=())
            path.write_bytes(saved)
            self.assertFalse((Path(predecessor).parent / "api/successor-reservation.json").exists())
        workflow.replace_setup(setup, draft, "Continue fixture", bootstrap_policy=())
        self.assertTrue((Path(predecessor).parent / "api/successor-reservation.json").is_file())
        self.assertEqual(original, {path: path.read_bytes() for path in original})
        value = workflow.contract(self.contract)
        lineage = workflow.GateFixLineage(value, "api")
        workflow.budget_continuity(value, "api", self.contract, gate_lineage=lineage)
        self.assertEqual(1, lineage.summary(0)["historical_used_attempts"])
        self.ready()
        self.implement()
        self.verify()
        digest = workflow.digest(self.contract, "api")
        self.assertEqual("ok", digest["status"], digest.get("errors"))
        self.assertEqual(1, digest["gate_fix_budget"]["historical_used_attempts"])
        completion = self.run / "completion.json"
        workflow.complete(self.contract, str(completion))
        certificate = state.load(completion)
        self.assertEqual(1, certificate["repos"]["api"]["gate_fix_budget"]["historical_used_attempts"])
        self.assertEqual("valid", workflow.validate_history(self.contract, "api")["status"])
        self.assertEqual(original, {path: path.read_bytes() for path in original})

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

    def exercise_repo_partial_review_fix(self, rotation=False, exhausted=False, failed_retry=False,
                                         evidence_only=False, unbound_evidence=False, repeated_retry=False,
                                         static_retry=False, race_retry=False):
        if rotation:
            subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
            subprocess.run(["git", "-C", str(self.repo), "add", "source.txt"], check=True)
            subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Fixture",
                            "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Initial"], check=True)
            self.initial = self.capture("initial-git.json")
        if not repeated_retry:
            other = self.root / "other-repo"
            other.mkdir()
            self.c["repos"].append("web")
            self.c["repo_paths"]["web"] = str(other)
            self.c["criteria"].append({**self.c["criteria"][0], "id": "web.ac-1", "repos": ["web"]})
            for group in ("required_gates", "pre_review_checks", "preflight_checks", "required_passes"):
                self.c[group]["web"] = copy.deepcopy(self.c[group]["api"])
        self.enable_policy()
        if rotation:
            self.c["author_rotation"] = "capsule"
            self.save("contract.json", self.c)
        self.ready()
        self.implement()
        if exhausted:
            for number in range(3):
                self.move("reviewed", review_path=self.review())
                self.source.write_text(f"plan-gap-{number}\n")
                phase = self.repair_pair(f"prior-gap-{number}", action="plan-gap")
                self.move("edited-unverified", action="plan-gap", repair_phase_id=phase)
                self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        finding = {"id": "api-1", "file": "source.txt", "line": 1, "severity": "Warning",
                   "status": "new", "category": "Logic", "description": "wrong output",
                   "recommendation": "fix result", "failure_scenario": "wrong result",
                   "verification_expectation": "assert output", "criterion_ids": ["fix.ac-1"],
                   "verification_kind": "static" if static_retry else "empirical"}
        self.move("needs-fix", review_path=self.review([finding]))
        prior_path, prior = workflow.history(self.run / "api")[-1][1:]
        args = dict(phase_id="partial", phase="review-fix", repo="api", agent_id="original-1",
                    round=prior["latest_review_round"], action="review-fix", previous_state_path=str(prior_path),
                    previous_state_sha256=workflow.sha(prior_path))
        if rotation:
            before = self.capture("partial-capsule-source.json")
            args["capsule_path"] = self.save("partial-capsule.json", self.artifact(
                written_by="original-1", source_fingerprint=prior["source_fingerprint"], manifest_path=before))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/partial-start.json"),
                                  event="phase-start", **args)
        self.source.write_text("partial\n")
        checkpoint = self.save("partial-applied.json", self.artifact(round=prior["latest_review_round"], applied=[],
                               failed=[{"id": "api-1", "reason": "check unavailable"}], skipped=[]))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/partial-end.json"),
                                  event="phase-end", status="blocked", end_reason="unknown",
                                  checkpoint_path=checkpoint,
                                  **{**args, "agent_id": "partial-author" if rotation else "original-1"})
        self.move("blocked", reason="check unavailable")
        if exhausted:
            result = workflow.review_fix_next(self.contract, "api", blocked_phase_id="partial", retry_phase_id="retry")
            self.assertIn("budget exhausted", result["blocker"]["message"])
            self.assertFalse((self.run / "telemetry/retry-start.json").exists())
            return
        next_capsule = None
        if rotation:
            source = self.capture("retry-capsule-source.json")
            fingerprint = state.checked_manifest(source)["fingerprint"]
            next_capsule = self.save("retry-capsule.json", self.artifact(
                written_by="partial-author", source_fingerprint=fingerprint, manifest_path=source))
            foreign = self.save("foreign-capsule.json", self.artifact(
                written_by="foreign", source_fingerprint=fingerprint, manifest_path=source))
            self.assertEqual("blocked", workflow.review_fix_next(self.contract, "api", foreign,
                             blocked_phase_id="partial", retry_phase_id="retry")["status"])
        result = workflow.review_fix_next(self.contract, "api", next_capsule,
                                          blocked_phase_id="partial", retry_phase_id="retry")
        self.assertEqual("ready", result["status"], result)
        interrupted_end = self.run / "telemetry/partial-end.json"
        saved_end = interrupted_end.read_bytes()
        saved_checkpoint = Path(checkpoint).read_bytes()
        wrong_checkpoint = json.loads(saved_checkpoint)
        wrong_checkpoint["failed"][0]["id"] = "foreign"
        Path(checkpoint).write_text(json.dumps(wrong_checkpoint))
        altered_end = json.loads(saved_end)
        altered_end["checkpoint_sha256"] = workflow.sha(checkpoint)
        interrupted_end.write_text(json.dumps(altered_end))
        wrong_findings = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                  blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("Each finding", wrong_findings["blocker"]["message"])
        Path(checkpoint).write_bytes(saved_checkpoint)
        interrupted_end.write_bytes(saved_end)
        altered_end = json.loads(saved_end)
        altered_end["agent_id"] = "foreign"
        interrupted_end.write_text(json.dumps(altered_end))
        wrong_author = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                blocked_phase_id="partial", retry_phase_id="retry")
        self.assertEqual("blocked", wrong_author["status"])
        interrupted_end.write_bytes(saved_end)
        with patch.object(workflow, "check_input_status", return_value=[{"check_id": "input", "status": "stale"}]):
            stale = workflow.review_fix_next(self.contract, "api", next_capsule,
                                              blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("Stale check inputs", stale["blocker"]["message"])
        captured = state.capture(self.repo, ["source.txt"])
        with patch.object(state, "capture", return_value={**captured, "fingerprint": "different"}):
            mismatch = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("source capture differs", mismatch["blocker"]["message"])
        command = ["python3", "-I", "-B", str(SCRIPT), "review-fix-next", "--contract", self.contract,
                   "--repo", "api", "--blocked-phase-id", "partial", "--retry-phase-id", "retry"]
        if next_capsule:
            command.extend(["--capsule-path", next_capsule])
        cli = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(0, cli.returncode, cli.stderr)
        self.assertEqual(result["recovery"], json.loads(cli.stdout)["recovery"])
        with patch.object(workflow, "review_budget_status", return_value={"exhausted": True}):
            exhausted = workflow.review_fix_next(self.contract, "api", next_capsule,
                                                  blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("budget exhausted", exhausted["blocker"]["message"])
        self.source.write_text("unrecorded edit\n")
        drift = workflow.review_fix_next(self.contract, "api", next_capsule,
                                         blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("differs", drift["blocker"]["message"])
        self.source.write_text("partial\n")
        extra_start = Path(self.save("telemetry/unregistered-start.json", {
            "phase": "review-fix", "event": "phase-start", "phase_id": "unregistered", "repo": "api",
            "at": datetime.now(timezone.utc).isoformat()}))
        extra_end = Path(self.save("telemetry/unregistered-end.json", {
            "phase": "review-fix", "event": "phase-end", "phase_id": "unregistered", "repo": "api",
            "at": datetime.now(timezone.utc).isoformat()}))
        overlap = workflow.review_fix_next(self.contract, "api", next_capsule,
                                           blocked_phase_id="partial", retry_phase_id="retry")
        self.assertIn("writer overlaps", overlap["blocker"]["message"])
        extra_start.unlink()
        extra_end.unlink()
        recovery = self.save("repo-recovery.json", result["recovery"])
        blocked_path, blocked = workflow.history(self.run / "api")[-1][1:]
        retry = dict(phase_id="retry", phase="review-fix", repo="api",
                     agent_id="partial-author" if rotation else "original-1", round=1,
                     action="review-fix", previous_state_path=str(blocked_path),
                     previous_state_sha256=workflow.sha(blocked_path))
        if rotation:
            retry["capsule_path"] = next_capsule
        artifact_paths = [self.run / "telemetry/partial-start.json", self.run / "telemetry/partial-end.json",
                          Path(checkpoint), Path(prior["review_path"]), Path(blocked["source_manifest"])]
        if rotation:
            artifact_paths.extend((Path(args["capsule_path"]), Path(next_capsule), Path(source)))
        for artifact in artifact_paths:
            original = artifact.read_bytes()
            for content in (original + b" ", None):
                if content is None:
                    artifact.unlink()
                else:
                    artifact.write_bytes(content)
                with self.subTest(artifact=artifact.name, missing=content is None), self.assertRaises((ValueError, OSError)):
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-start.json"),
                                              event="phase-start", repair_recovery_path=recovery, **retry)
                artifact.write_bytes(original)
        original_recovery = Path(recovery).read_text()
        for field, invalid in (("finding_ids", ["foreign"]), ("author_agent_id", "foreign"),
                               ("before_fingerprint", "foreign"), ("retry_phase_id", "foreign")):
            altered = json.loads(original_recovery)
            altered[field] = invalid
            Path(recovery).write_text(json.dumps(altered))
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "declaration mismatch"):
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-start.json"),
                                          event="phase-start", repair_recovery_path=recovery, **retry)
        Path(recovery).write_text(original_recovery)
        original_checkpoint = Path(checkpoint).read_bytes()
        Path(checkpoint).write_text("{}")
        self.assertIn("checkpoint", workflow.review_fix_next(
            self.contract, "api", next_capsule, blocked_phase_id="partial", retry_phase_id="retry")["blocker"]["message"].lower())
        Path(checkpoint).write_bytes(original_checkpoint)
        Path(checkpoint).unlink()
        self.assertEqual("blocked", workflow.review_fix_next(
            self.contract, "api", next_capsule, blocked_phase_id="partial", retry_phase_id="retry")["status"])
        Path(checkpoint).write_bytes(original_checkpoint)
        phase_command = ["python3", "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                         "--repo", "api", "--phase-id", "retry", "--phase", "review-fix", "--event",
                         "phase-start", "--agent-id", retry["agent_id"], "--action", "review-fix", "--round", "1",
                         "--previous-state-path", str(blocked_path), "--previous-state-sha256", workflow.sha(blocked_path),
                         "--repair-recovery-path", recovery, "--out", str(self.run / "telemetry/retry-start.json")]
        if next_capsule:
            phase_command.extend(["--capsule-path", next_capsule])
        attempts = [subprocess.Popen(phase_command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    for _ in range(2)]
        results = []
        for process in attempts:
            output, error = process.communicate()
            results.append((process.returncode, output, error))
        self.assertEqual([0, 1], sorted(result[0] for result in results), results)
        self.assertEqual(1, workflow.review_budget_status(self.contract, "api")["reserved_passes"])
        self.assertEqual("open", workflow.review_budget_status(self.contract, "api")["reserved_phase_status"])
        self.assertEqual(workflow.review_budget_status(self.contract, "api")["remaining_passes"],
                         workflow.digest(self.contract, "api")["review_budget"]["remaining"])
        with self.assertRaisesRegex(ValueError, "pending repo partial repair reserves"):
            workflow.slice_transition(self.contract, "api", "slice-a", str(self.run / "schedule.json"),
                                      str(self.run / "slice-request.json"), str(self.run / "slice-state.json"))
        successor = {**self.c, "run_id": "successor"}
        with self.assertRaisesRegex(ValueError, "unsettled partial repair"):
            workflow.GateFixLineage(successor, "api").audit(self.contract, set())
        with self.assertRaisesRegex(ValueError, "reserves"):
            workflow.phase_from_flags(self.contract, str(self.run / "telemetry/other-start.json"),
                                      event="phase-start", **{**retry, "phase_id": "other"})
        with self.assertRaisesRegex(ValueError, "reserves"):
            self.move("blocked", reason="cannot bypass reservation")
        if failed_retry:
            missing_result = workflow.review_fix_next(self.contract, "api", retry_phase_id="retry-2",
                                                      failed_retry_phase_id="retry")
            self.assertEqual("blocked", missing_result["status"])
            self.assertFalse((self.run / "telemetry/retry-2-start.json").exists())
            retry_checkpoint = self.save("retry-failed-applied.json", self.artifact(
                round=1, applied=[], failed=[{"id": "api-1", "reason": "check unavailable"}], skipped=[]))
            retry_author = "retry-author" if rotation else "original-1"
            workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-end.json"),
                                      event="phase-end", status="blocked", end_reason="unknown",
                                      checkpoint_path=retry_checkpoint, **{**retry, "agent_id": retry_author})
            inspected = workflow.inspect_failed_repo_retry(
                self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                self.run / "telemetry/retry-start.json")
            self.assertEqual(retry_author, inspected["author_agent_id"])
            self.assertEqual(["api-1"], inspected["finding_ids"])
            continuation_capsule = None
            if rotation:
                capsule_source = self.capture("failed-retry-capsule-source.json")
                continuation_capsule = self.save("failed-retry-capsule.json", self.artifact(
                    written_by=retry_author, source_fingerprint=state.checked_manifest(capsule_source)["fingerprint"],
                    manifest_path=capsule_source))
            continuation = workflow.prepare_repo_retry_continuation(
                self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                "retry", "retry-2", continuation_capsule)
            self.assertEqual("retry", continuation["failed_phase_id"])
            self.assertEqual("retry-2", continuation["retry_phase_id"])
            self.assertEqual(["api-1"], continuation["finding_ids"])
            budget = workflow.review_budget_status(self.contract, "api")
            with patch.object(workflow, "review_budget_status",
                              return_value={**budget, "used_passes": budget["limit"]}):
                with self.assertRaisesRegex(ValueError, "exceeds budget"):
                    workflow.prepare_repo_retry_continuation(
                        self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                        "retry", "retry-2", continuation_capsule)
            with self.assertRaisesRegex(ValueError, "already used"):
                workflow.prepare_repo_retry_continuation(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    "retry", "partial", continuation_capsule)
            self.source.write_text("unobserved drift\n")
            with self.assertRaisesRegex(ValueError, "differs from blocked state"):
                workflow.prepare_repo_retry_continuation(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    "retry", "retry-2", continuation_capsule)
            self.source.write_text("partial\n")
            retry_end = self.run / "telemetry/retry-end.json"
            original_end = retry_end.read_bytes()
            for failed_status in ("failed", "interrupted"):
                altered_end = json.loads(original_end)
                altered_end["status"] = failed_status
                retry_end.write_text(json.dumps(altered_end))
                workflow.inspect_failed_repo_retry(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    self.run / "telemetry/retry-start.json")
            retry_end.write_bytes(original_end)
            for field, altered in (("agent_id", retry["agent_id"] if rotation else "foreign"), ("status", "passed"),
                                   ("previous_state_sha256", "0" * 64)):
                invalid = json.loads(original_end)
                invalid[field] = altered
                retry_end.write_text(json.dumps(invalid))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    workflow.inspect_failed_repo_retry(
                        self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                        self.run / "telemetry/retry-start.json")
            invalid = json.loads(original_end)
            invalid["repair_source"]["manifest"]["fingerprint"] = "0" * 64
            retry_end.write_text(json.dumps(invalid))
            with self.assertRaisesRegex(ValueError, "source observation mismatch"):
                workflow.inspect_failed_repo_retry(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    self.run / "telemetry/retry-start.json")
            retry_end.write_bytes(original_end)
            saved_retry_checkpoint = Path(retry_checkpoint).read_bytes()
            Path(retry_checkpoint).write_text("{}")
            with self.assertRaisesRegex(ValueError, "checkpoint seal mismatch"):
                workflow.inspect_failed_repo_retry(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    self.run / "telemetry/retry-start.json")
            Path(retry_checkpoint).write_bytes(saved_retry_checkpoint)
            self.assertEqual(1, workflow.review_budget_status(self.contract, "api")["reserved_passes"])
            self.assertEqual("blocked", workflow.review_budget_status(self.contract, "api")["reserved_phase_status"])
            self.assertEqual("blocked", workflow.digest(self.contract, "api")["review_budget"]["reserved_phase_status"])
            retry_end = self.run / "telemetry/retry-end.json"
            saved_retry_end = retry_end.read_bytes()
            invalid_retry_end = json.loads(saved_retry_end)
            invalid_retry_end["start_sha256"] = "0" * 64
            retry_end.write_text(json.dumps(invalid_retry_end))
            with self.assertRaisesRegex(ValueError, "Invalid reserved retry phase end"):
                workflow.review_budget_status(self.contract, "api")
            self.assertEqual("failed", workflow.digest(self.contract, "api")["checks"]["budget"])
            retry_end.write_bytes(saved_retry_end)
            blocked_retry = workflow.review_fix_next(self.contract, "api", next_capsule,
                blocked_phase_id="partial", retry_phase_id="another-retry")
            self.assertEqual("blocked", blocked_retry["status"])
            retry_start = self.run / "telemetry/retry-start.json"
            saved_start = retry_start.read_bytes()
            retry_start.unlink()
            with self.assertRaisesRegex(ValueError, "Retry phase start is missing"):
                workflow.review_budget_status(self.contract, "api")
            retry_start.write_bytes(saved_start)
            if race_retry:
                commands = []
                for identifier in ("race-1", "race-2"):
                    decision = workflow.review_fix_next(self.contract, "api", retry_phase_id=identifier,
                                                        failed_retry_phase_id="retry")
                    self.assertEqual("ready", decision["status"], decision)
                    declaration_path = self.save(f"{identifier}-recovery.json", decision["recovery"])
                    command = [sys.executable, "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                               "--repo", "api", "--phase-id", identifier, "--phase", "review-fix",
                               "--event", "phase-start", "--agent-id", retry_author, "--action", "review-fix",
                               "--round", "1", "--previous-state-path", str(blocked_path),
                               "--previous-state-sha256", workflow.sha(blocked_path),
                               "--repair-recovery-path", declaration_path,
                               "--out", str(self.run / f"telemetry/{identifier}-start.json")]
                    commands.append(command)
                processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                             for command in commands]
                outcomes = []
                for process in processes:
                    output, error = process.communicate()
                    outcomes.append((process.returncode, output, error))
                self.assertEqual([0, 1], sorted(item[0] for item in outcomes), outcomes)
                return
            if rotation:
                prepared = workflow.review_fix_next(self.contract, "api", continuation_capsule,
                                                    retry_phase_id="retry-2", failed_retry_phase_id="retry")
                self.assertEqual("ready", prepared["status"], prepared)
                continuation_path = self.save("rotated-retry-recovery.json", prepared["recovery"])
                workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-2-start.json"), event="phase-start",
                    repair_recovery_path=continuation_path, **{**retry, "phase_id": "retry-2",
                    "agent_id": retry_author, "capsule_path": continuation_capsule})
                workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-2-end.json"), event="phase-end",
                    status="blocked", end_reason="unknown", checkpoint_path=retry_checkpoint,
                    **{**retry, "phase_id": "retry-2", "agent_id": "next-author",
                       "capsule_path": continuation_capsule})
                later_source = self.capture("later-capsule-source.json")
                later_capsule = self.save("later-capsule.json", self.artifact(
                    written_by="next-author", source_fingerprint=state.checked_manifest(later_source)["fingerprint"],
                    manifest_path=later_source))
                later = workflow.review_fix_next(self.contract, "api", later_capsule,
                                                 retry_phase_id="retry-3", failed_retry_phase_id="retry-2")
                self.assertEqual("ready", later["status"], later)
                self.assertEqual("next-author", later["recovery"]["author_agent_id"])
            if repeated_retry:
                prepared = workflow.review_fix_next(self.contract, "api", retry_phase_id="retry-2",
                                                    failed_retry_phase_id="retry")
                self.assertEqual("ready", prepared["status"], prepared)
                self.assertEqual(continuation, prepared["recovery"])
                declaration_path = self.save("retry-2-recovery.json", continuation)
                second_start = workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-2-start.json"), event="phase-start",
                    repair_recovery_path=declaration_path, **{**retry, "phase_id": "retry-2"})
                context = workflow.repo_retry_evidence_context(
                    self.contract, workflow.contract(self.contract), "api", "retry-2", "api-1")
                self.assertEqual(workflow.sha(self.run / "telemetry/retry-2-start.json"),
                                 context["retry_start_sha256"])
                self.assertEqual("static" if static_retry else "empirical", context["verification_kind"])
                evidence_phase = "checker" if static_retry else "requirement-check"
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/proof-start.json"),
                    phase_id="proof", phase=evidence_phase, event="phase-start", repo="api",
                    recovery_phase_id="retry-2", finding_id="api-1")
                with self.assertRaisesRegex(ValueError, "not part"):
                    workflow.repo_retry_evidence_context(
                        self.contract, workflow.contract(self.contract), "api", "retry-2", "foreign")
                self.source.write_text("changed during proof\n")
                with self.assertRaisesRegex(ValueError, "source differs"):
                    workflow.repo_retry_evidence_context(
                        self.contract, workflow.contract(self.contract), "api", "retry-2", "api-1")
                with self.assertRaisesRegex(ValueError, "source differs"):
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/proof-end.json"),
                        phase_id="proof", phase=evidence_phase, event="phase-end", repo="api",
                        status="passed", checkpoint_path=retry_checkpoint,
                        recovery_phase_id="retry-2", finding_id="api-1")
                self.source.write_text("partial\n")
                observation = state.load(self.evidence("api-1", kind="static" if static_retry else "empirical",
                                                        producer="checker" if static_retry else "orchestrator"))
                Path(observation["artifact_paths"][0]).write_text("new observation for retry-2\n")
                observation["recovery_observation_phase_id"] = "proof"
                if static_retry:
                    observation["sites"] = ["source.txt:1"]
                observation_path = self.save("proof-observation.json", observation)
                proof_end = workflow.phase_from_flags(self.contract, str(self.run / "telemetry/proof-end.json"),
                    phase_id="proof", phase=evidence_phase, event="phase-end", repo="api",
                    status="passed", checkpoint_path=observation_path,
                    agent_id="checker-1" if static_retry else None,
                    recovery_phase_id="retry-2", finding_id="api-1")
                self.assertEqual(workflow.sha(observation_path), proof_end["checkpoint_sha256"])
                observed_paths = workflow.repo_retry_observation_paths(
                    workflow.contract(self.contract), "api", observation, "api-1",
                    self.run / "telemetry/retry-2-start.json")
                self.assertIn(str(Path(observation_path).resolve()), observed_paths)
                field = "assertion" if static_retry else "command"
                wrong_observation = {**observation, field: "different"}
                with self.assertRaisesRegex(ValueError, f"differs: {field}"):
                    workflow.repo_retry_observation_paths(
                        workflow.contract(self.contract), "api", wrong_observation, "api-1",
                        self.run / "telemetry/retry-2-start.json")
                argv_path = self.save("recovery-check-argv.json", [sys.executable, "-c", "print('verified')"])
                check_dir = self.run / "recovery-check"
                if not static_retry:
                    forged_check = subprocess.run(
                        [sys.executable, "-I", "-B", str(SCRIPT), "phase", "--contract", self.contract,
                         "--repo", "api", "--phase-id", "forged", "--phase", "requirement-check",
                         "--event", "phase-start", "--recovery-phase-id", "retry-2", "--finding-id", "api-1",
                         "--out", str(self.run / "telemetry/forged-start.json")], capture_output=True, text=True)
                    self.assertNotEqual(0, forged_check.returncode)
                    self.assertIn("must run through the runner", forged_check.stderr)
                    run_check = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
                     "recovery-evidence", "--contract", self.contract, "--repo", "api",
                     "--recovery-phase-id", "retry-2", "--finding-id", "api-1",
                     "--phase-id", "recovery-check", "--argv-json", argv_path,
                     "--out-dir", str(check_dir), "--assertion", "output verified",
                     "--environment", "fixture", "--data-scope", "fixture"],
                        capture_output=True, text=True)
                    self.assertEqual(0, run_check.returncode, run_check.stderr)
                    evidence_input = state.load(check_dir / "evidence-input.json")
                    prepared = workflow.record_evidence_record(self.contract, "api", evidence_input,
                                                                str(self.run / "recovery-check-evidence.json"))
                    self.assertEqual(workflow.sha(self.run / "telemetry/retry-2-start.json"),
                                     prepared["repo_repair_start_sha256"])
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-2-end.json"),
                    event="phase-end", status="failed", end_reason="unknown", checkpoint_path=retry_checkpoint,
                    **{**retry, "phase_id": "retry-2"})
                status = workflow.review_budget_status(self.contract, "api")
                self.assertEqual("retry-2", status["reserved_phase_id"])
                self.assertEqual("failed", status["reserved_phase_status"])
                competing = {**continuation, "retry_phase_id": "retry-fork"}
                competing_path = self.save("retry-fork-recovery.json", competing)
                competing_start = copy.deepcopy(second_start)
                competing_start["phase_id"] = "retry-fork"
                competing_start["repair_recovery_path"] = competing_path
                competing_start["repair_recovery_sha256"] = workflow.sha(competing_path)
                competing_start_path = Path(self.save("telemetry/retry-fork-start.json", competing_start))
                with self.assertRaisesRegex(ValueError, "Competing reserved retry continuations"):
                    workflow.review_budget_status(self.contract, "api")
                competing_start_path.unlink()
                next_retry = workflow.prepare_repo_retry_continuation(
                    self.contract, workflow.contract(self.contract), "api", workflow.history(self.run / "api"),
                    "retry-2", "retry-3")
                self.assertEqual("retry-2", next_retry["failed_phase_id"])
                self.assertIn(str(retry_end.resolve()), next_retry["artifact_hashes"])
                third_recovery = self.save("retry-3-recovery.json", next_retry)
                workflow.phase_from_flags(
                    self.contract, str(self.run / "telemetry/retry-3-start.json"), event="phase-start",
                    repair_recovery_path=third_recovery, **{**retry, "phase_id": "retry-3"})
                third_check = self.run / "recovery-check-3"
                if static_retry:
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/recovery-check-3-start.json"),
                        phase_id="recovery-check-3", phase="checker", event="phase-start", repo="api",
                        recovery_phase_id="retry-3", finding_id="api-1")
                    third_observation = state.load(self.evidence("api-1", kind="static", producer="checker"))
                    Path(third_observation["artifact_paths"][0]).write_text("new observation for retry-3\n")
                    third_observation.update(recovery_observation_phase_id="recovery-check-3", sites=["source.txt:1"])
                    third_observation_path = self.save("third-inspection.json", third_observation)
                    workflow.phase_from_flags(self.contract, str(self.run / "telemetry/recovery-check-3-end.json"),
                        phase_id="recovery-check-3", phase="checker", event="phase-end", repo="api",
                        status="passed", agent_id="checker-2", checkpoint_path=third_observation_path,
                        recovery_phase_id="retry-3", finding_id="api-1")
                    checker_end_path = self.run / "telemetry/recovery-check-3-end.json"
                    saved_checker_end = checker_end_path.read_bytes()
                    invalid_checker_end = json.loads(saved_checker_end)
                    invalid_checker_end["agent_id"] = "original-1"
                    checker_end_path.write_text(json.dumps(invalid_checker_end))
                    with self.assertRaisesRegex(ValueError, "independent"):
                        workflow.record_evidence_record(self.contract, "api", third_observation,
                                                        str(self.run / "wrong-checker-proof.json"))
                    checker_end_path.write_bytes(saved_checker_end)
                    evidence_input = third_observation
                else:
                    stale_dir = self.run / "recovery-check-stale"
                    stale_check = subprocess.run(
                        [sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
                         "recovery-evidence", "--contract", self.contract, "--repo", "api",
                         "--recovery-phase-id", "retry-3", "--finding-id", "api-1",
                         "--phase-id", "recovery-check-stale", "--argv-json", argv_path,
                         "--out-dir", str(stale_dir), "--assertion", "old output",
                         "--environment", "fixture", "--data-scope", "fixture"],
                        capture_output=True, text=True)
                    self.assertEqual(0, stale_check.returncode, stale_check.stderr)
                    identical_output = state.load(stale_dir / "evidence-input.json")
                    workflow.record_evidence_record(self.contract, "api", identical_output,
                                                    str(self.run / "identical-output-evidence.json"))
                    copied_input = {**identical_output, "artifact_paths": [str(check_dir / "execution.log")]}
                    with self.assertRaisesRegex(ValueError, "differs: artifact_paths"):
                        workflow.record_evidence_record(self.contract, "api", copied_input,
                                                        str(self.run / "stale-evidence.json"))
                    argv_path = self.save("recovery-check-3-argv.json", [sys.executable, "-c", "print('verified 3')"])
                    run_check = subprocess.run(
                    [sys.executable, "-I", "-B", str(SCRIPT.with_name("ship_run_checks.py")),
                     "recovery-evidence", "--contract", self.contract, "--repo", "api",
                     "--recovery-phase-id", "retry-3", "--finding-id", "api-1",
                     "--phase-id", "recovery-check-3", "--argv-json", argv_path,
                     "--out-dir", str(third_check), "--assertion", "output verified",
                     "--environment", "fixture", "--data-scope", "fixture"],
                        capture_output=True, text=True)
                    self.assertEqual(0, run_check.returncode, run_check.stderr)
                    evidence_input = state.load(third_check / "evidence-input.json")
                third_proof = str(self.run / "retry-3-proof.json")
                workflow.record_evidence_record(self.contract, "api", evidence_input, third_proof)
                result_file = self.save("retry-3-applied.json", self.artifact(
                    round=1, applied=[{"id": "api-1", "verified": "checked",
                    "verification_kind": "static" if static_retry else "empirical",
                    "evidence_paths": [third_proof]}], failed=[], skipped=[]))
                workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-3-end.json"),
                    event="phase-end", status="passed", checkpoint_path=result_file,
                    **{**retry, "phase_id": "retry-3"})
                value = workflow.contract(self.contract)
                events = workflow.history(self.run / "api")
                paths, author, record = workflow.validate_repo_partial_retry(
                    self.contract, value, "api", events, third_recovery, "retry-3",
                    workflow.event_manifest(value, "api", events[-1][2]), result_file)
                self.assertEqual("original-1", author)
                self.assertEqual("retry-2", record["failed_phase_id"])
                self.assertIn(str(retry_end.resolve()), paths)
                original = retry_end.read_bytes()
                retry_end.write_bytes(original + b" ")
                with self.assertRaises((ValueError, OSError)):
                    workflow.validate_repo_partial_retry(
                        self.contract, value, "api", events, third_recovery, "retry-3",
                        workflow.event_manifest(value, "api", events[-1][2]), result_file)
                retry_end.write_bytes(original)
                settled = self.move("edited-unverified", action="review-fix", repair_phase_id="retry-3",
                                    repo_repair_recovery_path=third_recovery, applied_path=result_file)
                self.assertEqual(1, settled["review_fix_count"])
                self.assertEqual(1, workflow.validate_history(self.contract, "api")["review_fix_count"])
                self.assertNotIn("reserved_passes", workflow.review_budget_status(self.contract, "api"))
                workflow.GateFixLineage(successor, "api").audit(Path(self.contract), set())
                audit = workflow.validate_history(self.contract, "api")
                successor["budget_continuity"] = [{
                    "repo": "api", "work_item": "work-1", "source_contract_path": self.contract,
                    "source_contract_sha256": workflow.sha(self.contract), "source_state_path": audit["state_path"],
                    "source_state_sha256": audit["state_sha256"], "source_history_sha256": audit["history_sha256"]}]
                workflow.reserve_predecessors(successor, self.root / "successor/contract.json", "f" * 64,
                                              successor, audit_only=True, direct_only=True)
                with self.assertRaises((ValueError, OSError)):
                    workflow.complete(self.contract, str(self.run / "completion.json"))
                with self.assertRaisesRegex(ValueError, "fresh repo pre-review"):
                    self.move("pre-review-passed", pre_review_evidence_paths=blocked["pre_review_evidence_paths"])
                self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
                dispositions = [{"id": "api-1", "status": "resolved", "reason": "checked",
                                 "evidence_paths": [third_proof]}]
                self.move("reviewed", review_path=self.review(dispositions=dispositions))
                self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
                assessment = self.save("repeated-retry-assessment.json", self.artifact(
                    producer="orchestrator", requirements_match=True, criteria=[{
                        "criterion_id": "fix.ac-1", "implementation": "met", "verification": "verified",
                        "reason": "scenario checked", "evidence_paths": [self.evidence("fix.ac-1")]}]))
                self.move("verified", assessment_path=assessment)
                self.assertEqual("verified", workflow.validate_history(self.contract, "api")["latest_status"])
                workflow.complete(self.contract, str(self.run / "completion.json"))
                certificate = state.load(self.run / "completion.json")
                self.assertEqual(1, certificate["repos"]["api"]["review_budget"]["used_passes"])
            return
        if not evidence_only:
            self.source.write_text("fixed\n")
        handoff = ({"capsule_handoff": {"capsule_path": next_capsule, "new_agent_id": "retry-author"}}
                   if rotation else {})
        unbound_proof = self.evidence("fix.ac-1")
        proof = state.load(unbound_proof)
        proof["claims"] = [{"id": "api-1", "assertion": "correct output"}]
        self.save(str(Path(unbound_proof).relative_to(self.run)), proof)
        unbound_applied = self.save("retry-unbound-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "output checked", "verification_kind": "empirical",
            "evidence_paths": [unbound_proof]}], failed=[], skipped=[]))
        with self.assertRaisesRegex(ValueError, "not bound to the retry"):
            workflow.validate_repo_finding_freshness(workflow.contract(self.contract), state.load(unbound_applied),
                self.run / "telemetry/retry-start.json", datetime.now(timezone.utc).isoformat())
        proof_path = str(self.run / "retry-finding-proof.json")
        workflow.record_evidence_record(self.contract, "api", proof, proof_path)
        applied = self.save("retry-applied.json", self.artifact(round=1, applied=[{
            "id": "api-1", "verified": "output checked", "verification_kind": "empirical",
            "evidence_paths": [unbound_proof if unbound_evidence else proof_path]}], failed=[], skipped=[]))
        workflow.phase_from_flags(self.contract, str(self.run / "telemetry/retry-end.json"),
                                  event="phase-end", status="passed", checkpoint_path=applied,
                                  **{**retry, "agent_id": "retry-author" if rotation else "original-1"})
        incomplete = self.save("retry-incomplete.json", self.artifact(round=1, applied=[],
                               failed=[{"id": "api-1", "reason": "not verified"}], skipped=[]))
        with self.assertRaisesRegex(ValueError, "checkpoint does not bind"):
            self.move("edited-unverified", action="review-fix", repair_phase_id="retry",
                      repo_repair_recovery_path=recovery, applied_path=incomplete, **handoff)
        with self.assertRaisesRegex(ValueError, "checkpoint does not bind"):
            self.move("edited-unverified", action="review-fix", repair_phase_id="retry",
                      repo_repair_recovery_path=recovery, applied_path=unbound_applied, **handoff)
        if unbound_evidence:
            with self.assertRaisesRegex(ValueError, "not bound to the retry"):
                self.move("edited-unverified", action="review-fix", repair_phase_id="retry",
                          repo_repair_recovery_path=recovery, applied_path=applied, **handoff)
            with self.assertRaisesRegex(ValueError, "reserves"):
                self.move("verified", assessment_path=str(self.run / "absent.json"))
            return
        request = self.save("retry-transition.json", {"status": "edited-unverified", "action": "review-fix",
            "repair_phase_id": "retry", "repo_repair_recovery_path": recovery, "applied_path": applied,
            "source_manifest": self.capture("retry-final-source.json"), "scope_path": self.scope,
            "baseline_dir": str(self.base), **handoff})
        output = self.run / "api" / f"state-{len(workflow.history(self.run / 'api')) + 1}.json"
        cli = subprocess.run(["python3", "-I", "-B", str(SCRIPT), "transition", "--contract", self.contract,
                              "--repo", "api", "--file", request, "--out", str(output)],
                             capture_output=True, text=True)
        self.assertEqual(0, cli.returncode, cli.stderr)
        event = state.load(output)
        self.assertEqual(1, event["review_fix_count"])
        if rotation:
            with self.assertRaisesRegex(ValueError, "already consumed"):
                workflow.check_repair_capsule(self.contract, workflow.contract(self.contract), "api",
                    args["capsule_path"], workflow.history(self.run / "api"), "original-1",
                    prior["source_fingerprint"], require_local_manifest=True)
        self.assertEqual(1, workflow.validate_history(self.contract, "api")["review_fix_count"])
        self.assertNotIn("reserved_passes", workflow.review_budget_status(self.contract, "api"))
        for path in (Path(applied), self.run / "telemetry/retry-start.json", self.run / "telemetry/retry-end.json"):
            original = path.read_bytes()
            for content in (original + b" ", None):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)
                with self.subTest(path=path.name, missing=content is None), self.assertRaises((ValueError, OSError)):
                    workflow.validate_history(self.contract, "api")
                path.write_bytes(original)
        self.assertEqual("blocked", workflow.review_fix_next(self.contract, "api", next_capsule,
                         blocked_phase_id="partial", retry_phase_id="retry")["status"])
        original_recovery = Path(recovery).read_bytes()
        Path(recovery).write_text("{}")
        with self.assertRaisesRegex(ValueError, "Immutable artifact changed"):
            workflow.validate_history(self.contract, "api")
        Path(recovery).write_bytes(original_recovery)
        with self.assertRaisesRegex(ValueError, "fresh repo pre-review"):
            self.move("pre-review-passed", pre_review_evidence_paths=blocked["pre_review_evidence_paths"])
        self.move("pre-review-passed", pre_review_evidence_paths=[self.evidence("early.tests")])
        dispositions = [{"id": "api-1", "status": "resolved", "reason": "checked",
                         "evidence_paths": [proof_path]}]
        self.move("reviewed", review_path=self.review(dispositions=dispositions))
        self.move("gates-passed", gate_evidence_paths=[self.evidence("gate.tests")])
        assessment = self.save("retry-assessment.json", self.artifact(producer="orchestrator",
            requirements_match=True, criteria=[{"criterion_id": "fix.ac-1", "implementation": "met",
            "verification": "verified", "reason": "scenario checked", "evidence_paths": [self.evidence("fix.ac-1")]}]))
        self.move("verified", assessment_path=assessment)
        audit = workflow.validate_history(self.contract, "api")
        self.assertEqual("verified", audit["latest_status"])
        successor = {**self.c, "run_id": "successor", "budget_continuity": [{
            "repo": "api", "work_item": "work-1", "source_contract_path": self.contract,
            "source_contract_sha256": workflow.sha(self.contract), "source_state_path": audit["state_path"],
            "source_state_sha256": audit["state_sha256"], "source_history_sha256": audit["history_sha256"]}]}
        workflow.reserve_predecessors(successor, self.root / "successor/contract.json", "f" * 64,
                                      successor, audit_only=True, direct_only=True)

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
