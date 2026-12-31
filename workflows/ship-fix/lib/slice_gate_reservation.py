"""Experimental: reserve a slice gate repair in the repository budget history."""

from contextlib import ExitStack
from datetime import datetime, timezone
import os
from pathlib import Path


def reserve(project, contract, repo, slice_id, *, workflow, checks, failure):
    contract = Path(contract)
    workflow.require(contract.is_absolute() and contract.name == "contract.json", "Invalid reservation contract")
    value = workflow.contract(str(contract))
    workflow.require(value.get("autonomy") is not None and not value.get("from_review")
                     and value.get("telemetry_policy", {}).get("agent_slice_implementation_required") is True,
                     "Slice gate reservation requires autonomous operation-bound slice authors")
    published = failure.publish(Path(project), contract, value, repo, slice_id, workflow=workflow, checks=checks)
    locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=checks.journal)
    deadline = checks.journal.autonomous_deadline(str(contract))
    with ExitStack() as stack:
        for fd in checks.journal.acquire_repository_locks(locks, deadline=deadline.isoformat() if deadline else None):
            stack.callback(os.close, fd)
        with workflow.prepare_run_artifact(str(contract), repo):
            value = workflow.contract(str(contract))
            events = workflow.history(contract.parent / repo, value)
            workflow.require(events, "Slice gate reservation requires repository history")
            workflow.check_related_budgets(value, repo, str(contract))
            audited = workflow.validate_history(str(contract), repo)
            record = failure.verify_historical(contract, value, repo, slice_id, published["path"], published["sha256"],
                                               published["record"]["state_path"], workflow=workflow, checks=checks)
            dependency = record.get("dependency_checkpoint")
            previous_slice = workflow.guarded_load(record["state_path"], value)
            integration_path = dependency["path"] if dependency else previous_slice.get("integration_path")
            checkpoint = workflow.guarded_load(integration_path, value) if integration_path else None
            failed_check = isinstance(checkpoint, dict) and checkpoint.get("kind") == "autonomous-slice-failed-check-checkpoint-v1"
            if failed_check:
                if dependency:
                    active = failure.dependency_module().active_checkpoint(contract, value, repo, slice_id,
                                                                             record["state_path"], workflow=workflow)
                    workflow.require(dependency == {"path": active["path"], "sha256": active["sha256"]},
                                     "Slice gate failure belongs to another dependency checkpoint")
                else:
                    workflow.require(not workflow.read_policy(value), "Failed-check gate repair requires unrestricted read policy")
                    digest = previous_slice.get("artifact_hashes", {}).get(integration_path)
                    workflow.require(isinstance(digest, str) and workflow.guarded_sha(integration_path, value) == digest,
                                     "Slice gate predecessor does not seal its integration checkpoint")
                    checkpoint = workflow.verify_failed_check_checkpoint(str(contract), repo, slice_id, integration_path, digest)
                    active = workflow.pending_slice_failed_check(str(contract), repo)
                    workflow.require(active is not None and checkpoint["reservation_path"] == active["path"]
                                     and checkpoint["reservation_sha256"] == active["sha256"]
                                     and {"path": checkpoint["authorization_path"], "sha256": checkpoint["authorization_sha256"]}
                                     == active["reference"], "Slice gate failure lacks its current failed-check authority")
                    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
                workflow.require(events[-1][2].get("status") in {"implemented", "edited-unverified", "reviewed", "reviewed-with-findings"},
                                 "Failed-check slice gate reservation has an invalid repository state")
            elif events[-1][2].get("status") == "gates-passed":
                gap = workflow.pending_slice_plan_gap(str(contract), repo)
                workflow.require(gap is not None and slice_id in gap["authorization"]["execution_order"],
                                 "Slice gate reservation lacks plan-gap authority")
            else:
                workflow.require(events[-1][2].get("status") == "ready", "Slice gate reservation requires ready repo")
            slice_events = workflow.history(contract.parent / repo / "slices" / slice_id, value)
            workflow.require(slice_events and str(slice_events[-1][1]) == record["state_path"]
                             and workflow.guarded_sha(slice_events[-1][1], value) == record["state_sha256"],
                             "Slice state changed before gate reservation")
            dependencies, exclusions = workflow.capture_policy(str(contract), repo)
            checked_scope = sorted(set(slice_events[-1][2]["touched"]) | set(dependencies))
            for item in record["failures"]:
                workflow.fresh(value, repo, item["source_path"], checked_scope, exclusions)
            reference = {"path": published["path"], "sha256": published["sha256"], "slice_id": slice_id,
                         "slice_state_path": published["record"]["state_path"],
                         "slice_state_sha256": published["record"]["state_sha256"]}
            for _, path, event in events:
                prior = event.get("slice_gate_reservation")
                if isinstance(prior, dict) and prior.get("path") == reference["path"]:
                    workflow.require(prior == reference, "Slice gate reservation differs from its original")
                    return {"status": "reserved", "state_path": str(path), "reservation": reference}
            workflow.require(audited["gate_fix_budget"]["remaining_attempts"] > 0, "Gate-fix budget exhausted")
            previous_path, previous = events[-1][1:]
            workflow.require(previous.get("gate_fix_count", 0) == audited["gate_fix_budget"]["current_used_attempts"],
                             "Repository gate-fix counter differs from the audited budget")
            count = previous.get("gate_fix_count", 0) + 1
            budget = dict(audited["gate_fix_budget"])
            budget["current_used_attempts"] = count
            budget["cumulative_used_attempts"] += 1
            budget["remaining_attempts"] = max(0, budget["limit"] - budget["cumulative_used_attempts"])
            seals = workflow.extend_seals(value, previous, [str(previous_path), published["path"],
                                          *published["record"]["artifact_hashes"]], None)
            event = {**previous, "sequence": len(events) + 1, "at": datetime.now(timezone.utc).isoformat(),
                     "gate_fix_count": count, "gate_fix_budget": budget, "slice_gate_reservation": reference,
                     "artifact_hashes": seals}
            output = contract.parent / repo / ("state-" + str(len(events) + 1) + ".json")
            workflow.guard_path(output, value)
            workflow.state.write_once(output, event, pinned=True)
            return {"status": "reserved", "state_path": str(output), "reservation": reference}
