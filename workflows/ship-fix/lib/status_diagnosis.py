"""Present the last observed controller result without changing run state."""

from pathlib import Path
import importlib.util


def describe(result):
    """Return a stable diagnostic projection of the recorded observation."""
    detail = result
    while isinstance(detail.get("last_result"), dict):
        detail = detail["last_result"]
    budgets = {}
    for name in ("technical_retries", "scope_reconciliation_retries",
                 "preflight_recovery_retries", "recovery_retries", "controller_retries"):
        used, limit = detail.get(name + "_used"), detail.get(name + "_limit")
        if type(used) is int and type(limit) is int and 0 <= used <= limit:
            budgets[name] = {"used": used, "limit": limit, "remaining": limit - used}
    precheck = detail.get("precheck")
    if isinstance(precheck, dict):
        used, limit = precheck.get("used_passes"), precheck.get("limit")
        remaining = precheck.get("remaining_passes")
        if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
            budgets["review_fix"] = {"used": used, "limit": limit, "remaining": remaining}
        gate = precheck.get("gate_fix_budget")
        if isinstance(gate, dict):
            used = gate.get("cumulative_used_attempts")
            limit = gate.get("limit")
            remaining = gate.get("remaining_attempts")
            if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
                budgets["gate_fix"] = {"used": used, "limit": limit, "remaining": remaining}
    status = result.get("status")
    if status in {"running", "stopping", "uncertain"}:
        action = "observe"
    elif status in {"stopped", "interrupted"}:
        action = "repeat-auto" if result.get("bootstrap_dir") and not result.get("contract_path") else "resume"
    elif status == "not-started":
        action = "repeat-auto" if result.get("bootstrap_dir") and not result.get("contract_path") else "start"
    elif status == "completed":
        action = "none"
    else:
        action = "inspect-evidence"
    evidence_keys = ("state_path", "review_path", "assessment_path", "evidence_paths", "checks", "gate_results",
                     "repairable_failures", "diagnostic", "failure", "digest", "precheck",
                     "scenario_observation", "dependency_observation", "check_id", "blocker",
                     "failed_phase_id", "attribution_path", "attribution_sha256", "routing",
                     "reservation_path", "authorization_path",
                     "handoff_observations", "handoff_path", "handoff_sha256",
                     "diagnostic_path", "descriptor_path", "controller_recovery_path",
                     "gate_path", "publication_path")
    observation = detail.get("observation")
    operation_status = observation.get("status") if isinstance(observation, dict) else detail.get("phase_status")
    operation = detail.get("phase_id")
    dependency = detail.get("dependency_observation")
    if isinstance(dependency, dict) and dependency.get("status") in {"running", "uncertain"}:
        operation, operation_status = dependency.get("operation"), dependency["status"]
    stage = detail.get("stage")
    if stage is None and result.get("bootstrap_dir") and not result.get("contract_path"):
        stage = "bootstrap"
    reason = result.get("reason") or detail.get("reason")
    if not reason and detail.get("phase_status") in {"failed", "blocked", "interrupted"}:
        reason = "Phase " + detail["phase_status"]
    return {"schema_version": 1, "stage": stage, "repo": detail.get("repo"),
            "slice_id": detail.get("slice_id"), "lifecycle_status": detail.get("lifecycle_status"),
            "operation": operation,
            "operation_status": operation_status, "reason": reason,
            "operation_reason": detail.get("reason"),
            "evidence": {key: detail[key] for key in evidence_keys if key in detail},
            "observation": observation, "budgets": budgets,
            "deadline_at": result.get("deadline_at") or detail.get("deadline_at"), "next_action": action}


def attach(result):
    return {**result, "diagnosis": describe(result)}


def attach_budget(result, contract, workflow, journal=None, runtime=None):
    """Add audited repair budgets when the current repository can be inspected."""
    result = attach(result)
    diagnostic = result["diagnosis"]
    repo = diagnostic.get("repo")
    identifier = diagnostic.get("operation")
    operation_unavailable = False
    if contract and identifier and journal is not None and runtime is not None:
        try:
            operations = Path(contract).parent / "operations"
            journal.validate_identifier(identifier)
            names = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                     "-stdout", "-stderr")
            runtime.guard(contract, [operations, *(operations / (identifier + suffix) for suffix in names)])
            observation = journal.inspect(operations, identifier)
            diagnostic["operation_status"] = observation.get("status")
            diagnostic["current_operation"] = observation
            if (observation.get("status") == "running"
                    or (observation.get("status") == "uncertain"
                        and observation.get("process", {}).get("status") != "exited")):
                diagnostic["next_action"] = "observe"
        except (OSError, ValueError, KeyError, TypeError) as error:
            diagnostic["operation_error"] = str(error)
            operation_unavailable = True
            if diagnostic["next_action"] != "observe":
                diagnostic["next_action"] = "inspect-evidence"
    if not contract:
        return result
    try:
        value = workflow.contract(str(contract)) if journal is not None and runtime is not None else {}
        limit = (value.get("autonomy") or {}).get("recovery_retries", 0) if isinstance(value, dict) else 0
        if limit:
            source = Path(__file__).with_name("recovery_ledger.py")
            runtime.guard(contract, [source, Path(__file__).with_name("recovery_probe.py")])
            spec = importlib.util.spec_from_file_location("ship_status_recovery_ledger", source)
            ledger = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(ledger)
            entries = ledger.history(Path(contract), value, workflow=workflow, journal=journal, runtime=runtime)
            diagnostic["budgets"]["recovery_retries"] = {"used": len(entries), "limit": limit,
                                                          "remaining": limit - len(entries)}
            blocker = diagnostic["evidence"].get("blocker")
            matching = next((entry for entry in reversed(entries) if entry[0]["blocker"] == blocker), None)
            if (blocker and result.get("status") == "blocked" and diagnostic["next_action"] != "observe"
                    and not operation_unavailable):
                if matching and matching[3] and matching[3]["status"] == "available":
                    diagnostic["next_action"] = "resume"
                elif len(entries) < limit or (matching and matching[3] is None):
                    diagnostic["next_action"] = "recover"
        if not repo:
            return result
        budget = workflow.review_budget_status(str(contract), repo)
        if budget.get("status") != "valid":
            return result
        used, limit, remaining = (budget.get("used_passes"), budget.get("limit"),
                                  budget.get("remaining_passes"))
        if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
            diagnostic["budgets"]["review_fix"] = {"used": used, "limit": limit, "remaining": remaining,
                                                     "reserved": budget.get("reserved_passes", 0),
                                                     "historical_used": budget.get("historical_used_passes", 0)}
        gate = budget.get("gate_fix_budget")
        if isinstance(gate, dict):
            used, limit, remaining = (gate.get("cumulative_used_attempts"), gate.get("limit"),
                                      gate.get("remaining_attempts"))
            if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
                diagnostic["budgets"]["gate_fix"] = {"used": used, "limit": limit, "remaining": remaining}
        diagnostic["budget_state_path"] = budget.get("state_path")
        diagnostic["budget_source_matches_state"] = budget.get("source_matches_state")
        slice_id = diagnostic.get("slice_id")
        if slice_id:
            slice_budget = workflow.review_budget_status(str(contract), repo, slice_id=slice_id)
            used, limit, remaining = (slice_budget.get("used_passes"), slice_budget.get("limit"),
                                      slice_budget.get("remaining_passes"))
            if (slice_budget.get("status") == "valid"
                    and all(type(item) is int and item >= 0 for item in (used, limit, remaining))):
                diagnostic["budgets"]["slice_review_fix"] = {"used": used, "limit": limit, "remaining": remaining,
                                                               "historical_used": slice_budget.get("historical_used_passes", 0)}
    except (OSError, ValueError, KeyError, TypeError) as error:
        diagnostic["budget_error"] = str(error)
        if diagnostic["next_action"] not in {"observe", "none"}:
            diagnostic["next_action"] = "inspect-evidence"
    return result
