"""Present the last observed controller result without changing run state."""

from pathlib import Path
import fcntl
import importlib.util
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import os
import re
import stat
from types import SimpleNamespace


EVIDENCE_KEYS = ("state_path", "review_path", "assessment_path", "evidence_paths", "checks", "gate_results", "preflight_recovery_path",
                 "repairable_failures", "diagnostic", "failure", "digest", "precheck", "scenario_observation",
                 "observation", "previous_observation", "failed_check_observation", "dispatch_observation",
                 "dependency_observation", "check_id", "check_stage", "blocker",
                 "failed_phase_id", "failed_phase_status", "failed_check_budget", "attribution_path",
                 "attribution_sha256", "routing", "reservation_path", "authorization_path", "authorization_sha256",
                 "handoff_observations", "handoff_path", "handoff_sha256", "diagnostic_path", "descriptor_path", "unregistered_paths",
                 "controller_recovery_path", "gate_path", "publication_path", "unresolved_operations",
                 "controller_observations", "bootstrap_target_receipt", "bootstrap_response", "bootstrap_observation",
                 "controller_observation")
WRAPPER_EVIDENCE_KEYS = ("unresolved_operations", "controller_observations", "bootstrap_target_receipt",
                         "bootstrap_response", "bootstrap_observation", "controller_observation")


def unconfirmed_observation(observation):
    if not isinstance(observation, dict):
        return False
    if observation.get("possibly_live") is True:
        return True
    process = observation.get("process")
    process_status = process.get("status") if isinstance(process, dict) else None
    if (observation.get("status") == "running" or process_status == "running"
            or (observation.get("status") == "uncertain" and isinstance(process, dict) and process_status != "exited")):
        return True
    nested = observation.get("observation")
    if isinstance(nested, dict):
        if unconfirmed_observation(nested):
            return True
        nested_process = nested.get("process")
        if nested.get("status") == "finished" or (isinstance(nested_process, dict) and nested_process.get("status") == "exited"):
            return False
    return observation.get("status") == "uncertain" and process_status != "exited"


def unresolved_live(item):
    if not isinstance(item, dict):
        return False
    observation = item.get("observation")
    if unconfirmed_observation(observation):
        return True
    process = observation.get("process") if isinstance(observation, dict) else None
    if (isinstance(observation, dict) and observation.get("status") != "finished"
            and isinstance(process, dict) and process.get("status") == "exited"):
        return False
    return item.get("error") == "Worker outcome is unconfirmed"


def valid_budget(used, limit, remaining, *, reserved=0):
    if not all(type(item) is int and item >= 0 for item in (used, limit, remaining, reserved)):
        return False
    return remaining == max(0, limit - used - reserved)


def recorded_budgets(detail):
    budgets = {}
    for name in ("technical_retries", "scope_reconciliation_retries",
                 "preflight_recovery_retries", "recovery_retries", "controller_retries"):
        used, limit = detail.get(name + "_used"), detail.get(name + "_limit")
        if type(used) is int and type(limit) is int and 0 <= used <= limit:
            budgets[name] = {"used": used, "limit": limit, "remaining": limit - used}
        elif used is None and type(limit) is int:
            minimum = detail.get(name + "_used_at_least")
            if type(minimum) is int and 0 <= minimum <= limit:
                budgets[name] = {"used": None, "used_at_least": minimum, "limit": limit, "remaining": None}
    failed = detail.get("failed_check_budget")
    if isinstance(failed, dict) and set(failed) == {"used", "limit", "remaining"}:
        used, limit, remaining = failed["used"], failed["limit"], failed["remaining"]
        if (all(type(item) is int for item in (used, limit, remaining)) and 0 <= used <= limit
                and remaining == limit - used):
            budgets["failed_check_technical_retries"] = {"used": used, "limit": limit, "remaining": remaining}
    precheck = detail.get("precheck")
    if isinstance(precheck, dict):
        if "used_passes" not in precheck and isinstance(precheck.get("budget"), dict):
            precheck = precheck["budget"]
        used, limit, remaining = precheck.get("used_passes"), precheck.get("limit"), precheck.get("remaining_passes")
        if valid_budget(used, limit, remaining, reserved=precheck.get("reserved_passes", 0)):
            budgets["review_fix"] = {"used": used, "limit": limit, "remaining": remaining}
            for source, target in (("reserved_passes", "reserved"), ("historical_used_passes", "historical_used"),
                                   ("cumulative_used_passes", "cumulative_used")):
                value = precheck.get(source)
                if type(value) is int and value >= 0:
                    budgets["review_fix"][target] = value
        gate = precheck.get("gate_fix_budget")
        if isinstance(gate, dict):
            used, limit, remaining = gate.get("cumulative_used_attempts"), gate.get("limit"), gate.get("remaining_attempts")
            if valid_budget(used, limit, remaining):
                budgets["gate_fix"] = {"used": used, "limit": limit, "remaining": remaining}
    return budgets


def additional_active_operations(layers):
    """Retain live unresolved attempts and nested controller provenance."""
    active = []
    for index, layer in enumerate(layers):
        unresolved = layer.get("unresolved_operations")
        if isinstance(unresolved, list):
            for item in unresolved:
                if unresolved_live(item):
                    active.append({"layer": index, "kind": "unresolved", "operation": item.get("operation"),
                                   "observation": item.get("observation"), "reason": item.get("error")})
        controllers = layer.get("controller_observations")
        if not isinstance(controllers, list):
            continue
        for entry in controllers:
            if not isinstance(entry, dict):
                continue
            node, seen, depth = entry.get("controller"), set(), 0
            controller_contract = node.get("contract_path") if isinstance(node, dict) else None
            controller_digest = node.get("controller_contract_sha256") if isinstance(node, dict) else None
            while isinstance(node, dict):
                if id(node) in seen or depth >= 256:
                    active.append({"layer": index, "kind": "unverified-controller", "operation": None,
                                   "bootstrap_operation": entry.get("operation")})
                    break
                seen.add(id(node))
                scope = {name: node[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in node}
                def add(kind, operation, observation=None, reason=None):
                    active.append({"layer": index, "controller_layer": depth, "kind": kind, "operation": operation,
                                   "bootstrap_operation": entry.get("operation"), "controller_contract": controller_contract,
                                   "controller_contract_sha256": controller_digest, "scope": scope,
                                   "observation": observation, "reason": reason})
                for key in ("observation", "dependency_observation"):
                    observation = node.get(key)
                    if unconfirmed_observation(observation):
                        operation = observation.get("operation") or (node.get("phase_id") if key == "observation" else None)
                        add(key, operation, observation)
                items = node.get("unresolved_operations")
                if isinstance(items, list):
                    for item in items:
                        if unresolved_live(item):
                            add("unresolved", item.get("operation"), item.get("observation"), item.get("error"))
                if node.get("status") in {"running", "stopping"}:
                    add("controller-phase" if depth and node.get("phase_id") else "controller", node.get("phase_id"))
                elif (node.get("status") == "uncertain" and
                      ((isinstance(node.get("phase_id"), str) and
                        not any(isinstance(node.get(key), dict) and isinstance(node[key].get("process"), dict)
                                and node[key]["process"].get("status") == "exited"
                                and (node[key].get("operation") == node.get("phase_id") or
                                     (key == "observation" and "operation" not in node[key]))
                                for key in ("observation", "dependency_observation")))
                       or node.get("reason") == "Supervisor control operation is in progress")):
                    add("controller", node.get("phase_id"), reason=node.get("reason"))
                nested = node.get("last_result")
                if not isinstance(nested, dict):
                    nested = node.get("controller_observation")
                node, depth = nested, depth + 1
    return active


def uncertain_outcomes(layers):
    """Keep exited processes with unconfirmed outcomes distinct from live work."""
    outcomes = []

    def collect(node, index, **provenance):
        def add(kind, operation, observation):
            process = observation.get("process") if isinstance(observation, dict) else None
            if (isinstance(observation, dict) and observation.get("status") != "finished"
                    and isinstance(process, dict) and process.get("status") == "exited"):
                outcomes.append({"layer": index, "kind": kind, "operation": operation,
                                 "observation": observation, **provenance})
        for key in ("observation", "dependency_observation"):
            observation = node.get(key)
            operation = observation.get("operation") if isinstance(observation, dict) else None
            add(key, operation or (node.get("phase_id") if key == "observation" else None), observation)
        unresolved = node.get("unresolved_operations")
        if isinstance(unresolved, list):
            for item in unresolved:
                if isinstance(item, dict):
                    add("unresolved", item.get("operation"), item.get("observation"))

    for index, layer in enumerate(layers):
        collect(layer, index)
        if (index > 0 and layer.get("status") == "completed" and isinstance(layer.get("phase_id"), str)
                and any(ancestor.get("completion_revalidation") is True for ancestor in layers[:index])):
            outcomes.append({"layer": index, "kind": "revalidated-phase", "operation": layer["phase_id"],
                             "observation": layer.get("observation")})
        controllers = layer.get("controller_observations")
        if not isinstance(controllers, list):
            continue
        for entry in controllers:
            if not isinstance(entry, dict):
                continue
            node, seen, depth = entry.get("controller"), set(), 0
            while isinstance(node, dict) and id(node) not in seen and depth < 256:
                seen.add(id(node))
                collect(node, index, bootstrap_operation=entry.get("operation"), controller_layer=depth)
                nested = node.get("last_result")
                if not isinstance(nested, dict):
                    nested = node.get("controller_observation")
                node, depth = nested, depth + 1
    return outcomes


def describe(result):
    """Return a stable diagnostic projection of the recorded observation."""
    detail = result
    layers = []
    deadlines = []
    deadline_audit_error = None
    controller_reason = None
    while True:
        layers.append(detail)
        for key in ("deadline_at", "bootstrap_deadline_at"):
            if key in detail:
                deadlines.append(detail[key])
        if detail.get("deadline_audit_error"):
            deadline_audit_error = str(detail["deadline_audit_error"])
        nested = detail.get("last_result")
        response = detail.get("bootstrap_response")
        if (not isinstance(nested, dict) and detail.get("stage") == "bootstrap"
                and detail.get("status") in {"running", "uncertain"} and isinstance(response, dict)
                and response.get("status") == "completed"):
            nested = detail.get("controller_observation")
            if isinstance(nested, dict) and nested.get("reason"):
                controller_reason = nested["reason"]
        if not isinstance(nested, dict):
            break
        detail = nested
    # Never combine a phase or its counters with a repository from another record.
    scope_keys = ("stage", "repo", "slice_id", "phase_id")
    context_layer, detail = max(enumerate(layers), key=lambda item: (sum(item[1].get(key) is not None for key in scope_keys), item[0]))
    revalidation = next(((index, layer) for index, layer in enumerate(layers)
                         if layer.get("completion_revalidation") is True), None)
    if revalidation is not None:
        context_layer, detail = revalidation
    budgets = recorded_budgets(detail)
    contexts = [{"layer": index, **{key: layer[key] for key in scope_keys if layer.get(key) is not None},
                 **({"reason": layer["reason"]} if layer.get("reason") else {}), "budgets": recorded_budgets(layer),
                 "evidence": {key: layer[key] for key in EVIDENCE_KEYS if key in layer and key not in WRAPPER_EVIDENCE_KEYS}}
                for index, layer in enumerate(layers)
                if (any(layer.get(key) is not None for key in scope_keys) or layer.get("reason") or recorded_budgets(layer)
                    or any(key in layer for key in EVIDENCE_KEYS if key not in WRAPPER_EVIDENCE_KEYS))]
    last_result_reason = next((layer["reason"] for layer in reversed(layers[1:]) if layer.get("reason")), None)
    status = result.get("status")
    unresolved_lists = [layer["unresolved_operations"] for layer in layers
                        if isinstance(layer.get("unresolved_operations"), list)]
    unresolved = [item for entries in unresolved_lists for item in entries]
    unconfirmed = any(unresolved_live(item) for item in unresolved)
    unconfirmed = unconfirmed or any(unconfirmed_observation(layer.get(key))
                                     for layer in layers for key in ("observation", "dependency_observation"))
    busy_controls = [(index, layer) for index, layer in enumerate(layers)
                     if layer.get("status") in {"running", "stopping", "uncertain"}
                     and layer.get("reason") == "Supervisor control operation is in progress"]
    unconfirmed = unconfirmed or bool(busy_controls)
    bare_operations = [(index, layer) for index, layer in enumerate(layers)
                       if (index > 0 or layer.get("status") == "running" or layer.get("reason") in
                           {"Bootstrap worker outcome requires reconciliation", "Bootstrap worker has no confirmed terminal evidence"}
                           or (layer.get("status") == "uncertain" and isinstance(layer.get("dependency_observation"), dict)
                               and layer["dependency_observation"].get("operation") != layer.get("phase_id")))
                       and layer.get("status") in {"running", "uncertain"} and isinstance(layer.get("phase_id"), str)
                       and not isinstance(layer.get("observation"), dict)
                       and (not isinstance(layer.get("dependency_observation"), dict)
                            or layer["dependency_observation"].get("operation") != layer["phase_id"])]
    unconfirmed = unconfirmed or bool(bare_operations)
    busy_locks = [(index, layer) for index, layer in enumerate(layers)
                  if layer.get("status") == "running" and layer.get("reason") in
                  {"Check worker lock is busy", "Slice check worker lock is busy"}]
    unconfirmed = unconfirmed or bool(busy_locks)
    active_operations = [{"layer": index, "kind": key,
                          "operation": observation.get("operation") or (layer.get("phase_id") if key == "observation" else None),
                          "scope": {name: layer[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in layer},
                          "observation": observation}
                         for index, layer in enumerate(layers) for key in ("observation", "dependency_observation")
                         if isinstance((observation := layer.get(key)), dict) and unconfirmed_observation(observation)]
    active_operations.extend({"layer": index, "kind": "phase", "operation": layer["phase_id"],
                              "scope": {name: layer[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in layer},
                              "observation": None} for index, layer in bare_operations)
    active_operations.extend({"layer": index, "kind": "worker-lock", "operation": layer.get("phase_id"),
                              "scope": {name: layer[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in layer},
                              "reason": layer["reason"], "observation": None} for index, layer in busy_locks)
    active_operations.extend({"layer": index, "kind": "controller-control", "operation": None,
                              "reason": layer["reason"], "observation": None} for index, layer in busy_controls)
    additional = additional_active_operations(layers)
    active_operations.extend(additional)
    unconfirmed = unconfirmed or bool(additional)
    outcomes = uncertain_outcomes(layers)
    if status in {"running", "stopping", "uncertain"}:
        action = "observe"
        if status == "uncertain" and result.get("reconciliation_required"):
            if not unconfirmed:
                action = "inspect-evidence"
    elif status in {"stopped", "interrupted"}:
        attribution = any(layer.get("stage") == "slice-check-attribution" and layer.get("observation_only") is True
                          for layer in layers)
        action = ("observe" if unconfirmed else "inspect-evidence") if attribution else (
            "repeat-auto" if result.get("bootstrap_dir") and not result.get("contract_path") else "resume")
        if status == "stopped" and result.get("stage") == "pre-start" and result.get("next_action") == "start":
            action = "start"
    elif status == "not-started":
        action = "repeat-auto" if result.get("bootstrap_dir") and not result.get("contract_path") else "start"
    elif status == "completed":
        action = "none"
    else:
        action = "inspect-evidence"
    if unconfirmed:
        action = "observe"
    elif outcomes:
        action = "inspect-evidence"
    elif status == "completed" and result.get("reconciliation_required") is True:
        action = "inspect-evidence"
    observation = detail.get("observation")
    operation_status = observation.get("status") if isinstance(observation, dict) else detail.get("phase_status")
    operation = detail.get("phase_id")
    dependency = detail.get("dependency_observation")
    if isinstance(dependency, dict) and dependency.get("status") in {"running", "uncertain"}:
        operation, operation_status = dependency.get("operation"), dependency["status"]
    stage = detail.get("stage")
    if stage is None and detail is result and result.get("bootstrap_dir") and not result.get("contract_path"):
        stage = "bootstrap"
    operation_source = ("bootstrap" if stage == "bootstrap" or
                        (detail is result and isinstance(result.get("bootstrap_response"), dict)
                         and isinstance(result.get("controller_observation"), dict)
                         and result["controller_observation"].get("status") == "not-started") else "controller")
    reason = result.get("reason") or detail.get("reason")
    if not reason and detail.get("phase_status") in {"failed", "blocked", "interrupted"}:
        reason = "Phase " + detail["phase_status"]
    evidence = {key: detail[key] for key in EVIDENCE_KEYS if key in detail}
    for key in WRAPPER_EVIDENCE_KEYS:
        if key not in evidence:
            for layer in reversed(layers):
                if key in layer:
                    evidence[key] = layer[key]
                    break
    if len(unresolved_lists) > 1:
        evidence["unresolved_operations"] = unresolved
    return {"schema_version": 1, "stage": stage, "repo": detail.get("repo"),
            "slice_id": detail.get("slice_id"), "lifecycle_status": detail.get("lifecycle_status"),
            "operation": operation,
            "operation_source": operation_source,
            "context_layer": context_layer,
            "operation_status": operation_status, "reason": reason,
            "operation_reason": detail.get("reason"),
            **({"controller_reason": controller_reason} if controller_reason is not None else {}),
            **({"last_result_reason": last_result_reason} if last_result_reason is not None else {}),
            **({"recorded_contexts": contexts} if len(contexts) > 1 else {}),
            **({"active_operations": active_operations} if active_operations else {}),
            **({"uncertain_operations": outcomes} if outcomes else {}),
            **({"completion_conflict": True} if status == "completed" and
               (unconfirmed or outcomes or result.get("reconciliation_required") is True) else {}),
            "evidence": evidence,
            "observation": observation, "budgets": budgets,
            "deadline_at": deadlines[0] if deadlines else None, "deadline_observations": deadlines, "next_action": action,
            **({"deadline_audit_error": deadline_audit_error} if deadline_audit_error else {})}


def attach(result):
    return enforce_deadline({**result, "diagnosis": describe(result)})


def matching_activity(diagnostic, identifier):
    return [item for item in diagnostic.get("active_operations", []) if item.get("operation") == identifier
            and item.get("layer") == diagnostic.get("context_layer") and "bootstrap_operation" not in item
            and item.get("kind") in {"phase", "observation", "dependency_observation", "worker-lock"}]


def reconcile_activity(result, diagnostic, matched, observation):
    """Replace a stale observation only for the currently inspected operation."""
    status = observation.get("status")
    process = observation.get("process")
    exited = status == "uncertain" and isinstance(process, dict) and process.get("status") == "exited"
    if status != "finished" and not exited:
        return
    outcomes = diagnostic.get("uncertain_operations", [])
    matched_outcomes = [item for item in outcomes if item.get("operation") == diagnostic.get("operation")
                        and item.get("layer") == diagnostic.get("context_layer")
                        and "bootstrap_operation" not in item and item.get("kind") in {"observation", "dependency_observation"}]
    if not matched and not matched_outcomes:
        return
    active = diagnostic.get("active_operations", [])
    remaining = [item for item in active if item not in matched]
    field = "settled_operations" if status == "finished" else "ended_operations"
    diagnostic[field] = [{"recorded": item, "current_observation": observation}
                         for item in (*matched, *matched_outcomes) if status == "finished" or item in matched]
    if status != "finished" and matched:
        retained = list(outcomes)
        for item in matched:
            if not any(other.get("operation") == item.get("operation") and other.get("layer") == item.get("layer")
                       and other.get("kind") == item.get("kind") for other in retained):
                retained.append({**item, "observation": observation})
        diagnostic["uncertain_operations"] = retained
    if status == "finished" and matched_outcomes:
        remaining_outcomes = [item for item in outcomes if item not in matched_outcomes]
        if remaining_outcomes:
            diagnostic["uncertain_operations"] = remaining_outcomes
        else:
            diagnostic.pop("uncertain_operations", None)
    if remaining or diagnostic.get("uncertain_operations"):
        if remaining:
            diagnostic["active_operations"] = remaining
        else:
            diagnostic.pop("active_operations", None)
            diagnostic["next_action"] = "inspect-evidence"
        return
    diagnostic.pop("active_operations", None)
    if result.get("status") == "completed":
        if status == "finished" and result.get("reconciliation_required") is not True:
            diagnostic.pop("completion_conflict", None)
            diagnostic["next_action"] = "none"
        else:
            diagnostic["next_action"] = "inspect-evidence"
        return
    if result.get("status") in {"running", "stopping"}:
        return
    diagnostic["next_action"] = ("resume" if status == "finished" and result.get("status") in {"stopped", "interrupted"}
                                 else "inspect-evidence")


def require_activity_inspection(result, diagnostic, matched, message):
    """Do not treat a missing or unbound operation as confirmed complete."""
    diagnostic["operation_binding_error"] = message
    if any(isinstance(item.get("observation"), dict) and item["observation"].get("possibly_live") is True
           for item in matched):
        diagnostic["next_action"] = "observe"
        return
    remaining = [item for item in diagnostic.get("active_operations", []) if item not in matched]
    if not remaining and result.get("status") not in {"running", "stopping"}:
        diagnostic["next_action"] = "inspect-evidence"


def finalize(result):
    """Keep a recorded completion visible without reporting it as settled while work is unconfirmed."""
    result = enforce_deadline(result)
    if result.get("status") in {"stopped", "interrupted"}:
        current = result
        for _ in range(64):
            if not isinstance(current, dict):
                break
            if current.get("stage") == "slice-check-attribution" and current.get("observation_only") is True:
                diagnostic = result["diagnosis"]
                diagnostic["next_action"] = "observe" if diagnostic.get("active_operations") else "inspect-evidence"
                break
            current = current.get("last_result")
    if (result.get("status") == "completed" and
            any(key in result["diagnosis"] for key in ("deadline_error", "deadline_audit_error", "budget_error"))):
        result["diagnosis"]["completion_conflict"] = True
        if result["diagnosis"]["next_action"] != "observe":
            result["diagnosis"]["next_action"] = "inspect-evidence"
    if result.get("status") == "completed" and result["diagnosis"].get("completion_conflict"):
        return {**result, "status": "uncertain", "recorded_status": "completed", "reconciliation_required": True}
    return result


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


def inspect_revalidated_phases(contract, result, diagnostic, journal, runtime):
    """Observe an earlier phase without replacing the revalidation blocker's scope."""
    operations = Path(contract).parent / "operations"
    for item in list(diagnostic.get("uncertain_operations", [])):
        if item.get("kind") != "revalidated-phase":
            continue
        identifier = item["operation"]
        layer = item["layer"]
        def matches(entry):
            return (entry.get("layer") == layer and entry.get("operation") == identifier
                    and "bootstrap_operation" not in entry
                    and entry.get("kind") in {"revalidated-phase", "phase", "observation", "dependency_observation", "worker-lock"})
        def require_inspection():
            others = [entry for entry in diagnostic.get("active_operations", []) if not matches(entry)]
            if (not others and not diagnostic.get("inspected_live_operations")
                    and result.get("status") not in {"running", "stopping"}):
                diagnostic["next_action"] = "inspect-evidence"
        try:
            journal.validate_identifier(identifier)
            suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr")
            runtime.guard(contract, [operations, *(operations / (identifier + suffix) for suffix in suffixes)])
            observed = journal.inspect(operations, identifier)
            if not isinstance(observed, dict) or observed.get("status") not in {"absent", "running", "finished", "uncertain"}:
                raise ValueError("Previous operation observation is invalid")
            item["current_observation"] = observed
            process = observed.get("process")
            if process is not None and not isinstance(process, dict):
                raise ValueError("Previous operation process observation is invalid")
            process_status = process.get("status") if isinstance(process, dict) else None
            if ((isinstance(process, dict) and process_status != "exited") or
                    (observed["status"] in {"running", "uncertain"} and process_status != "exited")):
                diagnostic["next_action"] = "observe"
                diagnostic.setdefault("inspected_live_operations", []).append({"operation": identifier,
                    "layer": item["layer"], "observation": observed})
                continue
            if observed["status"] == "absent" or (observed["status"] == "running" and process_status == "exited"):
                item["observation_error"] = "Previous operation outcome requires evidence inspection"
                require_inspection()
                continue
            if not (observed["status"] == "finished" or
                    (observed["status"] == "uncertain" and process_status == "exited")):
                continue
            binding = runtime.state.controller_binding.current()
            digest = binding.get("contract_sha256") if isinstance(binding, dict) else None
            if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise ValueError("Previous operation needs its original controller binding")
            checked = journal.inspect_current(operations, identifier)
            if not isinstance(checked, dict) or checked.get("binding_status") == "unverified":
                raise ValueError("Previous operation binding could not be verified")
            item["current_observation"] = checked
            process = checked.get("process")
            if process is not None and not isinstance(process, dict):
                raise ValueError("Bound previous process observation is invalid")
            process_status = process.get("status") if isinstance(process, dict) else None
            if checked.get("status") not in {"absent", "running", "finished", "uncertain"}:
                raise ValueError("Bound previous operation observation is invalid")
            if ((isinstance(process, dict) and process_status != "exited") or
                    (checked.get("status") in {"running", "uncertain"} and process_status != "exited")):
                diagnostic["next_action"] = "observe"
                diagnostic.setdefault("inspected_live_operations", []).append({"operation": identifier,
                    "layer": item["layer"], "observation": checked})
                continue
            if checked["status"] == "absent" or (checked["status"] == "running" and process_status == "exited"):
                item["observation_error"] = "Bound previous operation outcome requires evidence inspection"
                require_inspection()
                continue
            ended_uncertain = checked.get("status") == "uncertain" and process_status == "exited"
            if checked.get("status") != "finished" and not ended_uncertain:
                continue
            names = ("active_operations",) if ended_uncertain else ("uncertain_operations", "active_operations")
            removed = [entry for name in names for entry in diagnostic.get(name, []) if matches(entry)]
            for name in names:
                remaining = [entry for entry in diagnostic.get(name, []) if not matches(entry)]
                if remaining:
                    diagnostic[name] = remaining
                else:
                    diagnostic.pop(name, None)
            field = "ended_operations" if ended_uncertain else "settled_operations"
            diagnostic.setdefault(field, []).extend({"recorded": entry, "current_observation": checked}
                                                    for entry in removed)
            if (not diagnostic.get("active_operations") and not diagnostic.get("inspected_live_operations")
                    and result.get("status") not in {"running", "stopping"}):
                diagnostic["next_action"] = "inspect-evidence"
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            item["observation_error"] = str(error)
            require_inspection()


def acquire_status_repository_locks(contract, locks, *, journal, runtime):
    """Take existing repository locks without creating directories or files."""
    if not isinstance(locks, list) or not locks:
        raise ValueError("Reviewer observation has no repository locks")
    root = Path(locks[0]["path"]).parent
    runtime.guard(contract, [Path("/tmp"), root, *(Path(item["path"]) for item in locks)])
    if root != journal.repository_locks.directory():
        raise ValueError("Invalid repository lock directory")
    descriptors, names = [], []
    try:
        with journal.open_directory(root) as directory:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError("Repository lock directory is not private")
            for item in locks:
                path = Path(item["path"])
                if (set(item) != {"path", "mode"} or item["mode"] not in {"shared", "exclusive"}
                        or path.parent != root or re.fullmatch(r"[0-9a-f]{64}\.lock", path.name) is None):
                    raise ValueError("Invalid repository lock")
                names.append(path.name)
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                descriptors.append(fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise ValueError("Invalid repository lock file")
                mode = fcntl.LOCK_EX if item["mode"] == "exclusive" else fcntl.LOCK_SH
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
        if names != sorted(set(names)):
            raise ValueError("Repository locks must be unique and sorted")
        return descriptors
    except BaseException:
        for fd in reversed(descriptors):
            os.close(fd)
        raise


@contextmanager
def observe_bound_failed_scenario(project, contract, value, saved, *, workflow, journal, runtime, ledger):
    """Revalidate a completed scenario failure without dispatch or publication."""
    contract = Path(contract)
    binding = runtime.state.controller_binding.current()
    stage, repo, phase = saved.get("stage"), saved.get("repo"), saved.get("phase_id")
    boundary = {"scenario-before": "before", "scenario-after": "after"}.get(stage)
    blocker, dependency = saved.get("blocker"), saved.get("dependency_observation")
    unavailable = (isinstance(blocker, str) and isinstance(dependency, dict)
                   and dependency.get("status") == "unavailable" and dependency.get("operation") == blocker
                   and saved.get("check_id") == "scenario.probe"
                   and saved.get("reason") == "Declared scenario dependency is unavailable")
    standalone = (blocker is None and saved.get("reason") ==
                  {"before": "The expected original symptom was not reproduced",
                   "after": "The final scenario did not observe the declared success"}.get(boundary)
                  and dependency is None)
    if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
            or not binding.get("contract_sha256") or saved.get("status") != "blocked"
            or boundary is None or repo not in value.get("repos", [])
            or not isinstance(phase, str)
            or re.fullmatch(r"auto-scenario-[0-9a-f]{64}(?:-retry-[1-9][0-9]*)?", phase) is None
            or not isinstance(saved.get("scenario_observation"), str)
            or saved.get("observation") != saved.get("scenario_observation") or not (standalone or unavailable)
            or saved.get("unresolved_operations") or saved.get("dispatch_observation")
            or saved.get("previous_observation") or saved.get("failed_check_observation") or saved.get("last_result")
            or saved.get("observation_only") is True or saved.get("reconciliation_required") is True):
        raise ValueError("Saved status does not identify a confirmed scenario failure")
    operations = contract.parent / "operations"
    task_path = operations / (phase + "-scenario-task.json")
    runtime.guard(contract, [project, contract.parent, operations, task_path, operations / (phase + ".lock")])
    task, _ = journal.read(task_path)
    participants = sorted(value.get("acceptance", {}).get("scenario_probes", {}))
    if not participants or any(item not in value["repos"] for item in participants):
        raise ValueError("Scenario participants cannot be verified")
    locks = journal.repository_locks.paths([value["repo_paths"][item] for item in participants], write=True)
    if not isinstance(task, dict) or task.get("locks") != locks or task.get("id") != phase:
        raise ValueError("Scenario task differs from the original participants")
    with ExitStack() as stack:
        directory = stack.enter_context(workflow.state.open_directory(operations))
        recovery = probe_worker = probe_task = None
        if unavailable:
            journal.validate_identifier(blocker)
            recovery_path = operations / "same-run-recovery.lock"
            runtime.guard(contract, [recovery_path, operations / "same-run-recovery.lock-anchor", operations / (blocker + ".lock")])
            recovery = os.open(recovery_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, recovery)
            fcntl.flock(recovery, fcntl.LOCK_SH | fcntl.LOCK_NB)
            ledger.verify_serialization_lock(directory, recovery, recovery_path.name)
            probe_task, _, probe_path, probe_sha = ledger.observation(contract, value, blocker, "unavailable",
                workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
            if (probe_task.get("repo") != repo or probe_task.get("phase_id") != phase
                    or probe_task.get("check_id") != "scenario.probe" or probe_task.get("boundary") != "before"
                    or probe_task.get("locks") != locks or dependency.get("path") != str(probe_path)
                    or dependency.get("sha256") != probe_sha):
                raise ValueError("Scenario dependency differs from its sealed observation")
        descriptors = acquire_status_repository_locks(contract, locks, journal=journal, runtime=runtime)
        for descriptor in descriptors:
            stack.callback(os.close, descriptor)
        worker = os.open(phase + ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, worker)
        fcntl.flock(worker, fcntl.LOCK_SH | fcntl.LOCK_NB)
        if unavailable:
            probe_worker = os.open(blocker + ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, probe_worker)
            fcntl.flock(probe_worker, fcntl.LOCK_SH | fcntl.LOCK_NB)
        root = stack.enter_context(workflow.state.open_directory(contract.parent))
        fcntl.flock(root, fcntl.LOCK_SH | fcntl.LOCK_NB)
        scenario = ledger.probe.scenario_adapter(contract=contract, value=value, workflow=workflow, runtime=runtime)
        module = scenario.scenario_module(contract=contract, value=value, workflow=workflow, journal=journal, runtime=runtime)
        def verify():
            runtime.guard(contract, [contract.parent, operations, task_path, *(Path(item["path"]) for item in locks)])
            for name, descriptor in [(phase, worker)] + ([(blocker, probe_worker)] if unavailable else []):
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
                        or not os.path.samestat(os.stat(name + ".lock", dir_fd=directory, follow_symlinks=False), info)):
                    raise ValueError("Scenario worker lock cannot be verified")
            if (not os.path.samestat(os.stat(contract.parent, follow_symlinks=False), os.fstat(root))
                    or not os.path.samestat(os.stat(operations.name, dir_fd=root, follow_symlinks=False), os.fstat(directory))
                    or not os.path.samestat(os.stat(phase + ".lock", dir_fd=directory, follow_symlinks=False), os.fstat(worker))):
                raise ValueError("Scenario observation serialization changed")
            journal.validate_lock_fds(locks, descriptors)
            deadline = journal.autonomous_deadline(str(contract))
            if deadline is None or deadline.isoformat() != saved.get("deadline_at") or datetime.now(timezone.utc) >= deadline:
                raise ValueError("Scenario observation deadline cannot be verified")
            current, _ = journal.read(task_path)
            if current != task or task.get("repo") != repo or task.get("boundary") != boundary:
                raise ValueError("Scenario task changed")
            ledger.require_confirmed_check(contract, phase, journal=journal, runtime=runtime)
            observed = journal.inspect_current(operations, phase)
            record = module.validate_finished(Path(project), contract, value, task)
            module.prior_retirements(Path(project), contract, value, task, deadline=deadline)
            if record.get("status") != saved["scenario_observation"]:
                raise ValueError("Scenario outcome differs from the saved status")
            expected_success = "reproduced" if boundary == "before" else "observed-success"
            if record.get("status") == expected_success:
                raise ValueError("Scenario outcome is not a failure")
            if unavailable:
                ledger.verify_serialization_lock(directory, recovery, recovery_path.name)
                if not os.path.samestat(os.stat(blocker + ".lock", dir_fd=directory, follow_symlinks=False), os.fstat(probe_worker)):
                    raise ValueError("Scenario dependency worker lock changed")
                ledger.history(contract, value, workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
                current_probe, _, current_path, current_sha = ledger.observation(contract, value, blocker, "unavailable",
                    workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
                if current_probe != probe_task or current_path != probe_path or current_sha != probe_sha:
                    raise ValueError("Scenario dependency observation changed")
                ledger.probe.preflight(str(contract), blocker, probe_task["argv"], probe_task["cwd"], None,
                                       probe_task["locks"], probe_task["deadline"], context=(workflow, journal, runtime, value))
                ledger.verify_serialization_lock(directory, recovery, recovery_path.name)
                if not os.path.samestat(os.stat(blocker + ".lock", dir_fd=directory, follow_symlinks=False), os.fstat(probe_worker)):
                    raise ValueError("Scenario dependency worker lock changed")
            ledger.require_confirmed_check(contract, phase, journal=journal, runtime=runtime)
            journal.validate_lock_fds(locks, descriptors)
            if (not os.path.samestat(os.stat(contract.parent, follow_symlinks=False), os.fstat(root))
                    or not os.path.samestat(os.stat(operations.name, dir_fd=root, follow_symlinks=False), os.fstat(directory))
                    or not os.path.samestat(os.stat(phase + ".lock", dir_fd=directory, follow_symlinks=False), os.fstat(worker))):
                raise ValueError("Scenario observation serialization changed")
            return {**saved, "observation": observed}
        projection = verify()
        yield projection, verify


@contextmanager
def observe_bound_unavailable_check(project, contract, value, saved, ledger, *, workflow, journal, runtime):
    """Reobserve one sealed failed check and its unavailable dependency without dispatch."""
    contract = Path(contract)
    binding = runtime.state.controller_binding.current()
    repo, phase, blocker = saved.get("repo"), saved.get("phase_id"), saved.get("blocker")
    dependency = saved.get("dependency_observation")
    stage = saved.get("stage")
    if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
            or not isinstance(binding.get("contract_sha256"), str)
            or saved.get("status") != "blocked" or saved.get("phase_status") != "blocked"
            or saved.get("failed_phase_status") != "failed"
            or saved.get("reason") != "Declared check dependency is unavailable"
            or stage not in {"pre-review", "gates"} or repo not in value.get("repos", [])
            or not isinstance(phase, str) or not phase.startswith("auto-" + stage + "-")
            or not isinstance(blocker, str) or not isinstance(dependency, dict)
            or dependency.get("status") != "unavailable" or dependency.get("operation") != blocker):
        raise ValueError("Saved status does not identify a confirmed unavailable dependency")
    operations = contract.parent / "operations"
    recovery_lock = operations / "same-run-recovery.lock"
    gate_lock = operations / "gates-step.lock"
    runtime.guard(contract, [project, contract.parent, operations, recovery_lock,
                             operations / "same-run-recovery.lock-anchor", gate_lock])
    with ExitStack() as stack:
        directory = stack.enter_context(workflow.state.open_directory(operations))
        recovery = os.open(recovery_lock.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, recovery)
        fcntl.flock(recovery, fcntl.LOCK_SH | fcntl.LOCK_NB)
        ledger.verify_serialization_lock(directory, recovery, recovery_lock.name)
        task, _, path, digest = ledger.observation(contract, value, blocker, "unavailable", workflow=workflow,
                                                   journal=journal, runtime=runtime, verify_binding=True)
        if (task.get("repo") != repo or task.get("phase_id") != phase or task.get("check_id") != saved.get("check_id")
                or task.get("boundary") != "before" or dependency.get("path") != str(path)
                or dependency.get("sha256") != digest):
            raise ValueError("Saved blocker differs from its sealed dependency observation")
        expected_locks = workflow.repo_handoffs.consumer_locks(value, repo, workflow=workflow, journal=journal)
        if task.get("locks") != expected_locks:
            raise ValueError("Dependency observation repository locks changed")
        repository_fds = acquire_status_repository_locks(contract, expected_locks, journal=journal, runtime=runtime)
        for descriptor in repository_fds:
            stack.callback(os.close, descriptor)
        gate = os.open(gate_lock.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        stack.callback(os.close, gate)
        fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
        workers = []
        for identifier in (phase, blocker):
            journal.validate_identifier(identifier)
            runtime.guard(contract, [operations / (identifier + ".lock")])
            descriptor = os.open(identifier + ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            stack.callback(os.close, descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            workers.append((identifier, descriptor))
        root = stack.enter_context(workflow.state.open_directory(contract.parent))
        fcntl.flock(root, fcntl.LOCK_SH | fcntl.LOCK_NB)

        def verify():
            runtime.guard(contract, [contract.parent, operations, gate_lock, recovery_lock,
                                     *(Path(item["path"]) for item in expected_locks)])
            if (not os.path.samestat(os.stat(contract.parent, follow_symlinks=False), os.fstat(root))
                    or not os.path.samestat(os.stat(operations.name, dir_fd=root, follow_symlinks=False), os.fstat(directory))
                    or not os.path.samestat(os.stat(gate_lock.name, dir_fd=directory, follow_symlinks=False), os.fstat(gate))):
                raise ValueError("Dependency observation serialization changed")
            ledger.verify_serialization_lock(directory, recovery, recovery_lock.name)
            journal.validate_lock_fds(expected_locks, repository_fds)
            for identifier, descriptor in workers:
                info = os.fstat(descriptor)
                named = os.stat(identifier + ".lock", dir_fd=directory, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) & 0o077 or not os.path.samestat(info, named)):
                    raise ValueError("Dependency observation worker lock changed")
            deadline = journal.autonomous_deadline(str(contract))
            if deadline is None or deadline.isoformat() != saved.get("deadline_at") or datetime.now(timezone.utc) >= deadline:
                raise ValueError("Dependency observation deadline cannot be verified")
            events = workflow.history(contract.parent / repo, value)
            if (not events or str(events[-1][1]) != task.get("state_path")
                    or workflow.guarded_sha(events[-1][1], value) != task.get("state_sha256")
                    or events[-1][2].get("status") not in ({"implemented", "edited-unverified"} if stage == "pre-review"
                                                            else {"reviewed", "reviewed-with-findings"})):
                raise ValueError("Dependency observation predecessor changed")
            ledger.history(contract, value, workflow=workflow, journal=journal, runtime=runtime,
                           verify_binding=True)
            current, _, current_path, current_digest = ledger.observation(contract, value, blocker, "unavailable",
                workflow=workflow, journal=journal, runtime=runtime, verify_binding=True)
            if current != task or current_path != path or current_digest != digest:
                raise ValueError("Dependency observation changed")
            ledger.require_confirmed_check(contract, phase, journal=journal, runtime=runtime)
            failed = journal.inspect_current(operations, phase)
            if failed != saved.get("observation"):
                raise ValueError("Failed check operation changed")
            ledger.probe.preflight(str(contract), blocker, task["argv"], task["cwd"], None, task["locks"], task["deadline"])
            ledger.verify_serialization_lock(directory, recovery, recovery_lock.name)
            journal.validate_lock_fds(expected_locks, repository_fds)
            for identifier, descriptor in workers:
                if not os.path.samestat(os.stat(identifier + ".lock", dir_fd=directory, follow_symlinks=False), os.fstat(descriptor)):
                    raise ValueError("Dependency observation worker lock changed")
            counters = ("technical_retries_used", "technical_retries_limit", "controller_retries_used",
                        "controller_retries_limit", "recovery_retries_used", "recovery_retries_used_at_least",
                        "recovery_retries_limit", "recovery_retries_remaining")
            return {"status": "blocked", "stage": stage, "repo": repo, "phase_id": phase,
                    "phase_status": "blocked", "failed_phase_status": "failed", "check_id": task["check_id"],
                    "blocker": blocker, "reason": saved["reason"], "lifecycle_status": events[-1][2]["status"],
                    "deadline_at": deadline.isoformat(), "observation": failed,
                    "dependency_observation": dependency, "evidence_paths": {task["check_id"]: task["failure_path"]},
                    **{name: saved[name] for name in counters if name in saved}}

        projection = verify()
        yield projection, verify


def verify_retired_reviewer(contract, value, diagnostic, ledger, workflow, journal, runtime, *, recorded=None):
    return verify_retired_host(contract, value, diagnostic, ledger, workflow, journal, runtime,
                               stage="review", prefix="auto-review-", check_id="reviewer.host-executable", recorded=recorded)


def verify_retired_author(contract, value, diagnostic, ledger, workflow, journal, runtime, *, recorded=None):
    return verify_retired_host(contract, value, diagnostic, ledger, workflow, journal, runtime,
                               stage="implementation", prefix="auto-implement-", check_id="author.host-executable", recorded=recorded)


def verify_retired_host(contract, value, diagnostic, ledger, workflow, journal, runtime, *, stage, prefix, check_id, recorded):
    """Verify a retired operation and its unavailable host probe under the original binding."""
    binding = runtime.state.controller_binding.current()
    identifier = diagnostic.get("operation")
    evidence = diagnostic.get("evidence", {})
    dependency = evidence.get("dependency_observation")
    host = evidence.get("diagnostic")
    retirement = host.get("retirement_evidence") if isinstance(host, dict) else None
    blocker = evidence.get("blocker")
    if (not isinstance(binding, dict) or binding.get("contract_path") != str(contract)
            or not isinstance(binding.get("contract_sha256"), str)
            or diagnostic.get("stage") != stage or evidence.get("failure") != "pre-intent"
            or not isinstance(identifier, str) or not identifier.startswith(prefix)
            or not isinstance(dependency, dict) or dependency.get("status") != "unavailable"
            or dependency.get("operation") != blocker or not isinstance(retirement, dict)):
        raise ValueError("Retired host recovery requires its original controller binding and observation")
    task, _, path, digest = ledger.observation(Path(contract), value, blocker, "unavailable",
                                                workflow=workflow, journal=journal, runtime=runtime,
                                                verify_binding=True)
    if (task.get("phase_id") != identifier or task.get("repo") != diagnostic.get("repo")
            or task.get("check_id") != check_id or task.get("boundary") != "before"
            or dependency.get("path") != str(path) or dependency.get("sha256") != digest
            or retirement.get("path") != task.get("failure_path")):
        raise ValueError("Host recovery observation does not bind the retired operation")
    marker = Path(retirement["path"])
    operations = Path(contract).parent / "operations"
    launch_path = operations / (identifier + "-worker-request.json")
    runtime.guard(contract, [marker, launch_path, operations / (identifier + "-worker-binding.json")])
    if workflow.guarded_sha(marker, value) != retirement.get("sha256"):
        raise ValueError("Host retirement evidence changed")
    launch, _ = journal.read(launch_path)
    expected_binding = journal.worker_binding_record_hash(journal.worker_binding_record(identifier, binding))
    if not isinstance(launch, dict) or launch.get("worker_binding_sha256") != expected_binding:
        raise ValueError("Host retirement has no matching controller binding")
    original_deadline = journal.autonomous_deadline(str(contract))
    now = datetime.now(timezone.utc)
    if original_deadline is not None and original_deadline <= now:
        raise ValueError("Original autonomous deadline reached")
    with ExitStack() as stack:
        for descriptor in acquire_status_repository_locks(contract, task["locks"], journal=journal, runtime=runtime):
            stack.callback(os.close, descriptor)
        run = Path(contract).parent
        runtime.guard(contract, [run])
        directory = stack.enter_context(workflow.state.open_directory(run))
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if workflow.contract(str(contract)) != value:
            raise ValueError("Contract changed during host retirement verification")
        workflow.require_slicer_work(str(contract), value)
        workflow.require(not workflow.guarded_exists(run / "setup-replacement.json", value),
                         "This setup run has been replaced")
        workflow.require_unreserved(value, str(contract), task["repo"])
        confirmed, _, confirmed_path, confirmed_digest = ledger.observation(
            Path(contract), value, blocker, "unavailable", workflow=workflow, journal=journal, runtime=runtime,
            verify_binding=True)
        if (confirmed != task or confirmed_path != path or confirmed_digest != digest
                or workflow.guarded_sha(marker, value) != retirement["sha256"]):
            raise ValueError("Host recovery evidence changed during verification")
        ledger.probe.preflight(str(contract), blocker, task["argv"], task["cwd"], None, task["locks"],
                               task["deadline"], context=(workflow, journal, runtime, value))
        if stage == "implementation":
            adapter = ledger.probe.author_adapter(contract=contract, runtime=runtime)
            counters = {}
            adapter.declaration(Path(contract), value, task["repo"], Path(task["state_path"]), identifier, check_id,
                                workflow=workflow, journal=journal, runtime=runtime, live=False,
                                probe_argv=task["argv"], counters=counters)
            projection_budget = diagnostic.get("budgets", {}).get("scope_reconciliation_retries", {})
            spent = recorded.get("scope_reconciliation_retries_used") if isinstance(recorded, dict) else None
            minimum = recorded.get("scope_reconciliation_retries_used_at_least") if isinstance(recorded, dict) else None
            actual = counters["scope_reconciliation_retries_used"]
            if ((spent is not None and (type(spent) is not int or spent != actual))
                    or (minimum is not None and (type(minimum) is not int or minimum < 0 or minimum > actual))
                    or (isinstance(projection_budget, dict) and projection_budget.get("used") is not None
                        and projection_budget["used"] != actual)):
                raise ValueError("Recorded scope-reconciliation budget conflicts with the original retry history")
    return {"path": str(marker), "sha256": retirement["sha256"], "blocker": blocker}


def retired_host_snapshot(contract, value, diagnostic, ledger, workflow, journal, runtime, *, bound, recorded=None):
    """Audit the recovery ledger and selected retired host operation together."""
    operations = Path(contract).parent / "operations"
    lock_path = operations / "same-run-recovery.lock"
    try:
        runtime.guard(contract, [operations, lock_path, operations / "same-run-recovery.lock-anchor"])
    except (OSError, ValueError) as error:
        raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required") from error
    with workflow.state.open_directory(operations) as directory:
        try:
            fd = os.open(lock_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except OSError as error:
            raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required") from error
        try:
            ledger.verify_serialization_lock(directory, fd, lock_path.name)
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            ledger.verify_serialization_lock(directory, fd, lock_path.name)
            entries = ledger.history(Path(contract), value, workflow=workflow, journal=journal, runtime=runtime,
                                     verify_binding=bound)
            try:
                verifier = verify_retired_author if diagnostic.get("stage") == "implementation" else verify_retired_reviewer
                verified = verifier(contract, value, diagnostic, ledger, workflow, journal, runtime, recorded=recorded)
                ledger.verify_serialization_lock(directory, fd, lock_path.name)
                return entries, verified, None
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                ledger.verify_serialization_lock(directory, fd, lock_path.name)
                return entries, None, error
        finally:
            os.close(fd)


def recovery_history_snapshot(contract, value, ledger, workflow, journal, runtime, *, bound, observe=None):
    """Observe the recovery ledger without waiting for or creating its writer lock."""
    operations = Path(contract).parent / "operations"
    lock_path = operations / "same-run-recovery.lock"
    try:
        runtime.guard(contract, [operations, lock_path, operations / "same-run-recovery.lock-anchor"])
    except (OSError, ValueError) as error:
        raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required") from error
    if not workflow.guarded_exists(operations, value):
        try:
            entries = ledger.history(Path(contract), value, workflow=workflow, journal=journal, runtime=runtime,
                                     verify_binding=bound)
        except (OSError, ValueError, TypeError, KeyError):
            if workflow.guarded_exists(operations, value):
                raise BlockingIOError("Recovery history changed during observation")
            raise
        if workflow.guarded_exists(operations, value):
            raise BlockingIOError("Recovery history changed during observation")
        return entries, observe(entries) if observe else None
    with workflow.state.open_directory(operations) as directory:
        try:
            fd = os.open(lock_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            try:
                os.stat("same-run-recovery.lock-anchor", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Recovery serialization lock is missing; reconciliation is required")
            def ensure_still_absent():
                try:
                    os.stat(lock_path.name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    return
                raise BlockingIOError("Recovery history changed during observation")
            try:
                entries = ledger.history(Path(contract), value, workflow=workflow, journal=journal, runtime=runtime,
                                         verify_binding=bound)
            except (OSError, ValueError, TypeError, KeyError):
                ensure_still_absent()
                raise
            ensure_still_absent()
            if entries:
                raise ValueError("Recovery serialization lock is missing for recorded requests")
            return entries, observe(entries) if observe else None
        except OSError as error:
            raise ValueError("Recovery serialization lock cannot be verified; reconciliation is required") from error
        try:
            def verify_lock():
                ledger.verify_serialization_lock(directory, fd, lock_path.name)
            verify_lock()
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            verify_lock()
            entries = ledger.history(Path(contract), value, workflow=workflow, journal=journal, runtime=runtime,
                                     verify_binding=bound)
            observation = observe(entries) if observe else None
            verify_lock()
            return entries, observation
        finally:
            os.close(fd)


def attach_budget(result, contract, workflow, journal=None, runtime=None):
    """Add audited repair budgets when the current repository can be inspected."""
    result = attach(result)
    diagnostic = result["diagnosis"]
    repo = diagnostic.get("repo")
    identifier = diagnostic.get("operation")
    operation_unavailable = False
    try:
        binding = runtime.state.controller_binding.current() if runtime is not None else None
    except (AttributeError, TypeError):
        binding = None
    digest = binding.get("contract_sha256") if isinstance(binding, dict) else None
    bound = (isinstance(binding, dict) and binding.get("contract_path") == str(contract)
             and isinstance(digest, str) and len(digest) == 64
             and all(char in "0123456789abcdef" for char in digest))
    if contract and identifier and diagnostic.get("operation_source") != "bootstrap" and journal is not None and runtime is not None:
        try:
            operations = Path(contract).parent / "operations"
            journal.validate_identifier(identifier)
            names = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                     "-stdout", "-stderr")
            runtime.guard(contract, [operations, *(operations / (identifier + suffix) for suffix in names)])
            observation = journal.inspect(operations, identifier)
            if not isinstance(observation, dict) or observation.get("status") not in {"absent", "running", "finished", "uncertain"}:
                raise ValueError("Current operation observation is invalid")
            diagnostic["operation_status"] = observation.get("status")
            diagnostic["current_operation"] = observation
            matched = matching_activity(diagnostic, identifier)
            process = observation.get("process")
            if process is not None and not isinstance(process, dict):
                raise ValueError("Current operation process observation is invalid")
            process_status = process.get("status") if isinstance(process, dict) else None
            process_live = isinstance(process, dict) and process_status != "exited"
            terminal = (observation.get("status") == "finished" or
                        (observation.get("status") == "uncertain" and isinstance(process, dict)
                         and process_status == "exited")) and not process_live
            if terminal or (observation.get("status") == "absent" and not process_live):
                try:
                    if observation.get("status") == "absent":
                        raise ValueError("Current operation record is absent; outcome requires evidence inspection")
                    if not bound:
                        raise ValueError("Current controller binding is unavailable")
                    checked = journal.inspect_current(operations, identifier)
                    if not isinstance(checked, dict) or checked.get("binding_status") == "unverified":
                        raise ValueError("Current operation binding could not be verified")
                    diagnostic["current_operation"] = checked
                    diagnostic["operation_status"] = checked.get("status")
                    checked_process = checked.get("process")
                    if checked_process is not None and not isinstance(checked_process, dict):
                        raise ValueError("Bound operation process observation is invalid")
                    checked_process_live = isinstance(checked_process, dict) and checked_process.get("status") != "exited"
                    if checked.get("status") == "running" or checked_process_live:
                        diagnostic["next_action"] = "observe"
                        diagnostic.setdefault("inspected_live_operations", []).append({"operation": identifier,
                            "observation": checked})
                        if result.get("status") == "completed":
                            diagnostic["completion_conflict"] = True
                    else:
                        checked_terminal = (checked.get("status") == "finished" or
                                            (checked.get("status") == "uncertain" and isinstance(checked_process, dict)
                                             and checked_process.get("status") == "exited"))
                        if not checked_terminal:
                            raise ValueError("Current operation outcome could not be verified")
                        reconcile_activity(result, diagnostic, matched, checked)
                        if checked.get("status") == "uncertain":
                            operation_unavailable = True
                            if result.get("status") == "completed":
                                diagnostic["completion_conflict"] = True
                            if diagnostic["next_action"] != "observe":
                                diagnostic["next_action"] = "inspect-evidence"
                except (OSError, ValueError, TypeError, AttributeError) as error:
                    operation_unavailable = True
                    if result.get("status") == "completed":
                        diagnostic["completion_conflict"] = True
                    if matched:
                        require_activity_inspection(result, diagnostic, matched, str(error))
                    else:
                        diagnostic["operation_binding_error"] = str(error)
                        if ((result.get("status") == "completed" and not diagnostic.get("active_operations")) or
                                diagnostic["next_action"] not in {"observe", "none"} or
                                (diagnostic["next_action"] == "observe" and not diagnostic.get("active_operations")
                                 and result.get("status") not in {"running", "stopping"})):
                            diagnostic["next_action"] = "inspect-evidence"
            if (process_live or (observation.get("status") in {"running", "uncertain"}
                                 and process_status != "exited")):
                diagnostic["next_action"] = "observe"
                diagnostic.setdefault("inspected_live_operations", []).append({"operation": identifier,
                    "observation": observation})
                if result.get("status") == "completed":
                    diagnostic["completion_conflict"] = True
            elif observation.get("status") == "running" and process_status == "exited":
                operation_unavailable = True
                diagnostic.setdefault("uncertain_operations", []).append({"kind": "current-operation",
                    "operation": identifier, "observation": observation})
                if result.get("status") == "completed":
                    diagnostic["completion_conflict"] = True
                if not diagnostic.get("active_operations") and result.get("status") not in {"running", "stopping"}:
                    diagnostic["next_action"] = "inspect-evidence"
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            diagnostic["operation_error"] = str(error)
            operation_unavailable = True
            if result.get("status") == "completed":
                diagnostic["completion_conflict"] = True
            matched = matching_activity(diagnostic, identifier)
            remaining = [item for item in diagnostic.get("active_operations", []) if item not in matched]
            if matched:
                require_activity_inspection(result, diagnostic, matched, str(error))
            elif (diagnostic["next_action"] != "observe" or
                    (not remaining and result.get("status") not in {"running", "stopping"})):
                diagnostic["next_action"] = "inspect-evidence"
    if contract and journal is not None and runtime is not None:
        inspect_revalidated_phases(contract, result, diagnostic, journal, runtime)
    if not contract:
        return finalize(result)
    try:
        value = workflow.contract(str(contract)) if journal is not None and runtime is not None else {}
        autonomy = (value.get("autonomy") or {}) if isinstance(value, dict) else {}
        try:
            audit_deadline(contract, value, autonomy, workflow, journal, runtime, diagnostic)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as error:
            diagnostic["deadline_audit_error"] = str(error)
        limit = autonomy.get("recovery_retries", 0)
        recorded_recovery = diagnostic["budgets"].get("recovery_retries")
        if limit or recorded_recovery is not None:
            source = Path(__file__).with_name("recovery_ledger.py")
            runtime.guard(contract, [source, Path(__file__).with_name("recovery_probe.py")])
            spec = importlib.util.spec_from_file_location("ship_status_recovery_ledger", source)
            ledger = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(ledger)
            def lost_lock(error):
                unresolved = ledger.lock_uncertain(Path(contract), diagnostic["evidence"].get("blocker"), str(error),
                    value, gates=SimpleNamespace(workflow=workflow, journal=journal, runtime=runtime))
                diagnostic["budget_error"] = str(error)
                previous = diagnostic["budgets"].get("recovery_retries", {})
                minimum = previous.get("used_at_least", previous.get("used", 0))
                if type(minimum) is not int or minimum < 0:
                    minimum = 0
                recorded_limit = previous.get("limit", limit)
                if type(recorded_limit) is not int or recorded_limit < 0:
                    recorded_limit = limit
                if recorded_limit != limit or minimum > recorded_limit:
                    diagnostic["budget_conflict"] = "Recorded recovery budget conflicts with the contract"
                diagnostic["budgets"]["recovery_retries"] = {"used": None, "used_at_least": minimum,
                                                               "limit": recorded_limit, "remaining": None}
                diagnostic["next_action"] = "observe"
                diagnostic["evidence"]["pending_recovery"] = {"possibly_live": True,
                    "observation": unresolved["observation"], "possible_operations": unresolved["possible_operations"]}
                if result.get("status") == "completed":
                    diagnostic["completion_conflict"] = True
                return finalize(result)
            def observe_pending(entries):
                pending = next((entry for entry in entries if entry[3] is None), None)
                if not pending:
                    return None
                task = pending[5]
                after_id = ledger.probe.identifier(task["state_sha256"], task["phase_id"], task["check_id"],
                                                   "after", pending[0]["reason"])
                operations = Path(contract).parent / "operations"
                journal.validate_identifier(after_id)
                names = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json",
                         "-stdout", "-stderr")
                runtime.guard(contract, [operations, *(operations / (after_id + suffix) for suffix in names)])
                return after_id, journal.inspect(operations, after_id)
            candidate = (bound and operation_unavailable and
                         diagnostic.get("current_operation", {}).get("status") == "absent" and
                         result.get("status") == "blocked" and diagnostic.get("stage") in {"review", "implementation"} and
                         not diagnostic.get("active_operations") and not diagnostic.get("uncertain_operations"))
            if candidate:
                try:
                    entries, verified, error = retired_host_snapshot(
                        contract, value, diagnostic, ledger, workflow, journal, runtime, bound=bound, recorded=result)
                except BlockingIOError:
                    diagnostic["budget_error"] = "Recovery history is being updated"
                    diagnostic["next_action"] = "observe"
                    return finalize(result)
                except (ValueError, FileNotFoundError) as error:
                    if isinstance(error, FileNotFoundError) or "Recovery serialization lock" in str(error):
                        return lost_lock(error)
                    raise
                if error is not None:
                    diagnostic["retirement_verification_error"] = str(error)
                    if isinstance(error, (BlockingIOError, TimeoutError)):
                        deadline = journal.autonomous_deadline(str(contract))
                        diagnostic["next_action"] = ("inspect-evidence" if deadline is not None and
                                                      deadline <= datetime.now(timezone.utc) else "observe")
                else:
                    diagnostic["evidence"]["verified_retirement"] = verified
                    diagnostic.pop("operation_binding_error", None)
                    operation_unavailable = False
                try:
                    selected, pending_observation = recovery_history_snapshot(contract, value, ledger, workflow, journal,
                                                                              runtime, bound=bound, observe=observe_pending)
                    if selected != entries:
                        raise BlockingIOError("Recovery history changed during observation")
                except BlockingIOError:
                    diagnostic["budget_error"] = "Recovery history is being updated"
                    diagnostic["next_action"] = "observe"
                    return finalize(result)
                except (ValueError, FileNotFoundError) as error:
                    if isinstance(error, FileNotFoundError) or "Recovery serialization lock" in str(error):
                        return lost_lock(error)
                    raise
            else:
                try:
                    entries, pending_observation = recovery_history_snapshot(contract, value, ledger, workflow, journal,
                                                                             runtime, bound=bound, observe=observe_pending)
                except BlockingIOError:
                    diagnostic["budget_error"] = "Recovery history is being updated"
                    diagnostic["next_action"] = "observe"
                    if result.get("status") == "completed":
                        diagnostic["completion_conflict"] = True
                    return finalize(result)
                except (ValueError, FileNotFoundError) as error:
                    if isinstance(error, FileNotFoundError) or "Recovery serialization lock" in str(error):
                        return lost_lock(error)
                    raise
            recorded_budget = diagnostic["budgets"].get("recovery_retries")
            if isinstance(recorded_budget, dict) and recorded_budget.get("limit") != limit:
                diagnostic["budgets"]["recovery_retries"] = {**recorded_budget, "observed": len(entries)}
                diagnostic["budget_error"] = "Recovery history conflicts with the recorded budget limit"
                if diagnostic["next_action"] != "observe":
                    diagnostic["next_action"] = "inspect-evidence"
            elif isinstance(recorded_budget, dict) and recorded_budget.get("used") is None:
                minimum = recorded_budget["used_at_least"]
                diagnostic["budgets"]["recovery_retries"] = {**recorded_budget, "observed": len(entries)}
                if recorded_budget["limit"] != limit or len(entries) < minimum:
                    diagnostic["budget_error"] = "Recovery history conflicts with the recorded budget lower bound"
                    if diagnostic["next_action"] != "observe":
                        diagnostic["next_action"] = "inspect-evidence"
            elif isinstance(recorded_budget, dict) and len(entries) < recorded_budget.get("used", 0):
                diagnostic["budgets"]["recovery_retries"] = {**recorded_budget, "observed": len(entries)}
                diagnostic["budget_error"] = "Recovery history conflicts with the recorded budget lower bound"
                if diagnostic["next_action"] != "observe":
                    diagnostic["next_action"] = "inspect-evidence"
            else:
                diagnostic["budgets"]["recovery_retries"] = {"used": len(entries), "limit": limit,
                                                              "remaining": limit - len(entries)}
            blocker = diagnostic["evidence"].get("blocker")
            matching = next((entry for entry in reversed(entries) if entry[0]["blocker"] == blocker), None)
            if matching and len(matching) > 4 and isinstance(matching[3], dict):
                outcome = matching[3]
                diagnostic["evidence"]["recovery_result"] = {
                    "request_path": str(matching[1]), "result_path": str(matching[4]), "status": outcome["status"],
                    "observation_path": outcome.get("after_path"), "observation_sha256": outcome.get("after_sha256")}
            pending = next((entry for entry in entries if entry[3] is None), None)
            if pending:
                if result.get("status") == "completed":
                    diagnostic["completion_conflict"] = True
                    if diagnostic["next_action"] != "observe":
                        diagnostic["next_action"] = "inspect-evidence"
                diagnostic["evidence"]["pending_recovery"] = {"blocker": pending[0]["blocker"],
                                                              "path": str(pending[1])}
                after_id, after = pending_observation
                diagnostic["evidence"]["pending_recovery"].update(operation=after_id, observation=after)
                if not isinstance(after, dict) or after.get("status") not in {"absent", "running", "finished", "uncertain"}:
                    raise ValueError("Pending recovery operation observation is invalid")
                process = after.get("process")
                if process is not None and not isinstance(process, dict):
                    raise ValueError("Pending recovery process observation is invalid")
                process_status = process.get("status") if isinstance(process, dict) else None
                if ((isinstance(process, dict) and process_status != "exited") or
                        (after.get("status") in {"running", "uncertain"} and process_status != "exited")):
                    diagnostic["next_action"] = "observe"
                elif after.get("status") in {"absent", "running", "uncertain"} and process_status == "exited":
                    diagnostic.setdefault("uncertain_operations", []).append({"kind": "recovery-probe",
                        "operation": after_id, "observation": after, "blocker": pending[0]["blocker"],
                        "path": str(pending[1])})
                    if diagnostic["next_action"] != "observe":
                        diagnostic["next_action"] = "inspect-evidence"
                elif (result.get("status") == "blocked" and diagnostic["next_action"] != "observe"
                      and diagnostic.get("operation_source") != "bootstrap" and not operation_unavailable
                      and not diagnostic.get("uncertain_operations")):
                    diagnostic["next_action"] = "recover" if pending[0]["blocker"] == blocker else "inspect-evidence"
                elif diagnostic["next_action"] not in {"observe", "none"}:
                    diagnostic["next_action"] = "inspect-evidence"
            elif (blocker and result.get("status") == "blocked" and diagnostic["next_action"] != "observe"
                  and diagnostic.get("operation_source") != "bootstrap" and not operation_unavailable
                  and not diagnostic.get("uncertain_operations")):
                if matching and matching[3] and matching[3]["status"] == "available":
                    diagnostic["next_action"] = "resume"
                elif len(entries) < limit:
                    diagnostic["next_action"] = "recover"
        if diagnostic.get("budget_error") and diagnostic.get("next_action") != "observe":
            diagnostic["next_action"] = "inspect-evidence"
        if not repo:
            return finalize(result)
        budget = workflow.review_budget_status(str(contract), repo)
        if budget.get("status") != "valid":
            diagnostic["budget_error"] = "Repository repair budget audit is unavailable"
            if diagnostic["next_action"] not in {"observe", "none"}:
                diagnostic["next_action"] = "inspect-evidence"
            return finalize(result)
        used, limit, remaining = (budget.get("used_passes"), budget.get("limit"),
                                  budget.get("remaining_passes"))
        diagnostic["budgets"].pop("review_fix", None)
        if not valid_budget(used, limit, remaining, reserved=budget.get("reserved_passes", 0)):
            diagnostic["budgets"].pop("gate_fix", None)
            raise ValueError("Repository repair budget counters are inconsistent")
        diagnostic["budgets"]["review_fix"] = {"used": used, "limit": limit, "remaining": remaining,
                                                 "reserved": budget.get("reserved_passes", 0),
                                                 "historical_used": budget.get("historical_used_passes", 0)}
        cumulative = budget.get("cumulative_used_passes")
        if type(cumulative) is int and cumulative >= 0:
            diagnostic["budgets"]["review_fix"]["cumulative_used"] = cumulative
        gate = budget.get("gate_fix_budget")
        if isinstance(gate, dict):
            used, limit, remaining = (gate.get("cumulative_used_attempts"), gate.get("limit"),
                                      gate.get("remaining_attempts"))
            diagnostic["budgets"].pop("gate_fix", None)
            if not valid_budget(used, limit, remaining):
                raise ValueError("Gate repair budget counters are inconsistent")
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
                return finalize(result)
            used, limit, remaining = (slice_budget.get("used_passes"), slice_budget.get("limit"),
                                      slice_budget.get("remaining_passes"))
            diagnostic["budgets"].pop("slice_review_fix", None)
            if not valid_budget(used, limit, remaining, reserved=slice_budget.get("reserved_passes", 0)):
                raise ValueError("Slice repair budget counters are inconsistent")
            diagnostic["budgets"]["slice_review_fix"] = {"used": used, "limit": limit, "remaining": remaining,
                                                           "historical_used": slice_budget.get("historical_used_passes", 0)}
            cumulative = slice_budget.get("cumulative_used_passes")
            if type(cumulative) is int and cumulative >= 0:
                diagnostic["budgets"]["slice_review_fix"]["cumulative_used"] = cumulative
    except (OSError, ValueError, KeyError, TypeError, OverflowError, AttributeError) as error:
        diagnostic["budget_error"] = str(error)
        if diagnostic["next_action"] not in {"observe", "none"}:
            diagnostic["next_action"] = "inspect-evidence"
    return finalize(result)
