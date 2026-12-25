"""Present the last observed controller result without changing run state."""

from pathlib import Path
import importlib.util
from datetime import datetime, timedelta, timezone


def describe(result):
    """Return a stable diagnostic projection of the recorded observation."""
    detail = result
    deadlines = []
    deadline_audit_error = None
    while True:
        for key in ("deadline_at", "bootstrap_deadline_at"):
            if key in detail:
                deadlines.append(detail[key])
        if detail.get("deadline_audit_error"):
            deadline_audit_error = str(detail["deadline_audit_error"])
        if not isinstance(detail.get("last_result"), dict):
            break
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
        if status == "uncertain" and result.get("reconciliation_required"):
            unresolved = result.get("unresolved_operations", [])
            if not isinstance(unresolved, list):
                unresolved = []
            unconfirmed = any(isinstance(item, dict) and
                              (item.get("error") == "Worker outcome is unconfirmed"
                               or (isinstance(item.get("observation"), dict)
                                   and ((isinstance(item["observation"].get("process"), dict)
                                         and item["observation"]["process"].get("status") == "running")
                                        or (item["observation"].get("status") in {"running", "uncertain"}
                                            and (not isinstance(item["observation"].get("process"), dict)
                                                 or item["observation"]["process"].get("status") != "exited")))))
                              for item in unresolved)
            if not unconfirmed:
                action = "inspect-evidence"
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
                     "reservation_path", "authorization_path", "authorization_sha256",
                     "handoff_observations", "handoff_path", "handoff_sha256",
                     "diagnostic_path", "descriptor_path", "controller_recovery_path",
                     "gate_path", "publication_path", "unresolved_operations", "controller_observations",
                     "bootstrap_target_receipt", "bootstrap_response", "bootstrap_observation", "controller_observation")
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
            "evidence": {key: detail[key] if key in detail else result[key]
                         for key in evidence_keys if key in detail or key in result},
            "observation": observation, "budgets": budgets,
            "deadline_at": deadlines[0] if deadlines else None, "deadline_observations": deadlines, "next_action": action,
            **({"deadline_audit_error": deadline_audit_error} if deadline_audit_error else {})}


def attach(result):
    return enforce_deadline({**result, "diagnosis": describe(result)})


def enforce_deadline(result):
    """Never recommend new work after the recorded deadline or an invalid deadline."""
    diagnostic = result["diagnosis"]
    deadlines = diagnostic.get("deadline_observations", [])
    if not deadlines:
        if "deadline_audit_error" in diagnostic and diagnostic["next_action"] not in {"observe", "none"}:
            diagnostic["next_action"] = "inspect-evidence"
        return result
    parsed_deadlines = []
    diagnostic.pop("deadline_error", None)
    diagnostic.pop("deadline_expired", None)
    for deadline in deadlines:
        try:
            parsed = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError("Deadline needs a timezone")
            parsed_deadlines.append((parsed, deadline))
        except (AttributeError, TypeError, ValueError, OverflowError):
            diagnostic["deadline_error"] = "Invalid recorded deadline"
    if parsed_deadlines:
        earliest, earliest_text = min(parsed_deadlines, key=lambda item: item[0])
        diagnostic["earliest_deadline_at"] = earliest_text
        if "original_deadline_at" in diagnostic:
            diagnostic["deadline_at"] = diagnostic["original_deadline_at"]
            original = datetime.fromisoformat(diagnostic["original_deadline_at"])
            diagnostic["deadline_disagreement"] = any(parsed != original for parsed, _ in parsed_deadlines)
        else:
            diagnostic["deadline_at"] = earliest_text
        diagnostic["deadline_expired"] = earliest <= datetime.now(timezone.utc)
    if (diagnostic.get("deadline_expired") or "deadline_error" in diagnostic or "deadline_audit_error" in diagnostic) and diagnostic["next_action"] not in {"observe", "none"}:
        diagnostic["next_action"] = "inspect-evidence"
    return result


def audit_deadline(contract, value, autonomy, workflow, journal, runtime, diagnostic):
    if type(autonomy.get("deadline_seconds")) is int and autonomy["deadline_seconds"] > 0:
        run = Path(contract).parent
        operations = run / "operations"
        binding = operations / "scheduler-start.json"
        scheduler, supervisor = operations / "scheduler.lock", operations / "supervisor-config.json"
        runtime.guard(contract, [run / "run.json", operations, binding, scheduler, supervisor,
                                 Path(__file__).with_name("runtime_access.py")])
        if workflow.guarded_exists(binding, value):
            deadline = journal.autonomous_deadline(str(contract))
            if not isinstance(deadline, datetime) or deadline.tzinfo is None or deadline.utcoffset() is None:
                raise ValueError("Autonomous deadline binding is invalid")
            diagnostic["deadline_observations"].append(deadline.isoformat())
            diagnostic["original_deadline_at"] = deadline.isoformat()
            diagnostic["deadline_source"] = "scheduler-binding"
        elif workflow.guarded_exists(scheduler, value) or workflow.guarded_exists(supervisor, value):
            raise ValueError("Autonomous deadline binding is missing")
        else:
            metadata, _ = journal.read(run / "run.json")
            if (not isinstance(metadata, dict) or metadata.get("schema_version") != 2
                    or any(metadata.get(key) != value.get(key) for key in ("run_id", "workflow", "repos"))
                    or not isinstance(metadata.get("description"), str) or not metadata["description"].strip()
                    or (value.get("workflow") == "ship" and metadata.get("plan_path") != value.get("plan_path"))):
                raise ValueError("Run metadata does not match the contract")
            started = journal.parse_deadline(metadata.get("started_at"))
            approved = journal.parse_deadline(autonomy.get("approved_at"))
            if (not isinstance(started, datetime) or started.tzinfo is None or started.utcoffset() is None
                    or not isinstance(approved, datetime) or approved.tzinfo is None or approved.utcoffset() is None
                    or started > datetime.now(timezone.utc) or approved > datetime.now(timezone.utc)):
                raise ValueError("Run start or authorization time is invalid")
            deadline = started + timedelta(seconds=autonomy["deadline_seconds"])
            if value.get("autonomy_deadline_at") is not None:
                deadline = min(deadline, journal.parse_deadline(value["autonomy_deadline_at"]))
            diagnostic["deadline_observations"].append(deadline.isoformat())
            diagnostic["original_deadline_at"] = deadline.isoformat()
            diagnostic["deadline_source"] = "run-metadata"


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
        return enforce_deadline(result)
    try:
        value = workflow.contract(str(contract)) if journal is not None and runtime is not None else {}
        autonomy = (value.get("autonomy") or {}) if isinstance(value, dict) else {}
        try:
            audit_deadline(contract, value, autonomy, workflow, journal, runtime, diagnostic)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as error:
            diagnostic["deadline_audit_error"] = str(error)
        limit = autonomy.get("recovery_retries", 0)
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
            pending = next((entry for entry in entries if entry[3] is None), None)
            if pending:
                diagnostic["evidence"]["pending_recovery"] = {"blocker": pending[0]["blocker"],
                                                              "path": str(pending[1])}
                task = pending[5]
                after_id = ledger.probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"],
                                                   "after", pending[0]["reason"])
                operations = Path(contract).parent / "operations"
                journal.validate_identifier(after_id)
                names = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                         "-stdout", "-stderr")
                runtime.guard(contract, [operations, *(operations / (after_id + suffix) for suffix in names)])
                after = journal.inspect(operations, after_id)
                diagnostic["evidence"]["pending_recovery"].update(operation=after_id, observation=after)
                if (after.get("status") == "running" or (after.get("status") == "uncertain"
                        and after.get("process", {}).get("status") != "exited")):
                    diagnostic["next_action"] = "observe"
                elif (result.get("status") == "blocked" and diagnostic["next_action"] != "observe"
                      and not operation_unavailable):
                    diagnostic["next_action"] = "recover" if pending[0]["blocker"] == blocker else "inspect-evidence"
                elif diagnostic["next_action"] not in {"observe", "none"}:
                    diagnostic["next_action"] = "inspect-evidence"
            elif (blocker and result.get("status") == "blocked" and diagnostic["next_action"] != "observe"
                  and not operation_unavailable):
                if matching and matching[3] and matching[3]["status"] == "available":
                    diagnostic["next_action"] = "resume"
                elif len(entries) < limit:
                    diagnostic["next_action"] = "recover"
        if not repo:
            return enforce_deadline(result)
        budget = workflow.review_budget_status(str(contract), repo)
        if budget.get("status") != "valid":
            diagnostic["budget_error"] = "Repository repair budget audit is unavailable"
            if diagnostic["next_action"] not in {"observe", "none"}:
                diagnostic["next_action"] = "inspect-evidence"
            return enforce_deadline(result)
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
            if slice_budget.get("status") != "valid":
                diagnostic["budget_error"] = "Slice repair budget audit is unavailable"
                if diagnostic["next_action"] not in {"observe", "none"}:
                    diagnostic["next_action"] = "inspect-evidence"
                return enforce_deadline(result)
            used, limit, remaining = (slice_budget.get("used_passes"), slice_budget.get("limit"),
                                      slice_budget.get("remaining_passes"))
            if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
                diagnostic["budgets"]["slice_review_fix"] = {"used": used, "limit": limit, "remaining": remaining,
                                                               "historical_used": slice_budget.get("historical_used_passes", 0)}
    except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as error:
        diagnostic["budget_error"] = str(error)
        if diagnostic["next_action"] not in {"observe", "none"}:
            diagnostic["next_action"] = "inspect-evidence"
    return enforce_deadline(result)
