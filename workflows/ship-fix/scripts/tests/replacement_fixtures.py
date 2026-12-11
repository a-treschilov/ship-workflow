"""Scenario-specific lifecycle test helpers."""

import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch

from lifecycle_context import SCRIPT, state, workflow


class ReplacementFixture:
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
                if extra_success:
                    extra = {**binding, "phase_id": "extra-success"}
                    workflow.phase_from_flags(predecessor, str(self.run / "telemetry/extra-success-start.json"),
                                              event="phase-start", **extra)
                self.source.write_text("gate repair\n")
            workflow.phase_from_flags(predecessor, str(end), event="phase-end", status=status,
                                      end_reason={"failed": "api-error", "blocked": "unknown",
                                                  "passed": "done"}[status], **binding)
        if extra_success:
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
