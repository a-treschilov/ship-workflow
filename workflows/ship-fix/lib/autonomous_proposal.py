"""Compile an untrusted setup proposal into a bounded autonomous contract candidate.

This module does not publish a run, read a plan, or establish semantic approval.
The caller supplies the approved bytes, authorization, repository mapping and
the independently selected rubrics; lifecycle validation remains mandatory.
"""

import copy
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
from pathlib import Path


_path = Path(__file__).resolve().parent.parent / "scripts" / "ship_state.py"
_spec = importlib.util.spec_from_file_location("ship_proposal_state", _path)
state = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(state)
_handoff_spec = importlib.util.spec_from_file_location("ship_proposal_handoffs", Path(__file__).with_name("repo_handoffs.py"))
handoffs = importlib.util.module_from_spec(_handoff_spec)
_handoff_spec.loader.exec_module(handoffs)

PROTECTED = {"schema_version", "workflow", "run_id", "repos", "repo_paths", "autonomy", "telemetry_policy",
             "author_rotation", "plan_path", "approved_snapshot", "plan_sha256", "required_passes",
             "read_excludes", "inherited_read_policy", "autonomy_deadline_at", "initialize_all_repos"}
POLICY = {"repair_phase_required": True, "end_reason_required": True, "run_local_seals": True,
          "agent_review_required": True, "agent_implementation_required": True, "agent_repair_required": True,
          "agent_gate_repair_required": True, "agent_checker_required": True, "agent_plan_gap_required": True,
          "local_input_binding_required": True, "agent_deliverable_binding_required": True,
          "agent_handoff_binding_required": True, "non_git_inventory_required": True,
          "cross_repo_checker_binding_required": True}


def compile_candidate(project_root, run_dir, workflow, original_request, authorization, approved_at,
                      repositories, rubrics, read_policy, proposal, *, plan_path=None, approved_plan=None,
                      deadline_at=None):
    """Return canonical contract bytes and scope descriptors from a prepared proposal."""
    project, run = Path(project_root), Path(run_dir)
    if (not project.is_absolute() or not run.is_absolute() or ".." in project.parts or ".." in run.parts
            or workflow not in {"ship", "fix"} or run.parent != project / "plans" / ("." + workflow + "-runs")):
        raise ValueError("Run must be directly under the selected project workflow directory")
    state.relative_path(run.name)
    if not isinstance(original_request, str) or not original_request.strip():
        raise ValueError("Original user request is required")
    if not isinstance(authorization, str) or not authorization.strip():
        raise ValueError("Explicit user autonomy authorization is required")
    if not isinstance(approved_at, str):
        raise ValueError("Autonomy authorization time is required")
    try:
        timestamp = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid autonomy authorization time") from error
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("Autonomy authorization time requires a timezone")
    if timestamp > datetime.now(timezone.utc):
        raise ValueError("Autonomy authorization time cannot be in the future")
    if deadline_at is not None:
        if not isinstance(deadline_at, str):
            raise ValueError("Invalid autonomous deadline")
        try:
            deadline = datetime.fromisoformat(deadline_at.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError("Invalid autonomous deadline") from error
        now = datetime.now(timezone.utc)
        if (deadline.tzinfo is None or deadline.utcoffset() is None or deadline <= now
                or deadline > now + timedelta(days=1)):
            raise ValueError("Autonomous deadline must be within the next 24 hours")
    if not isinstance(repositories, list) or not repositories:
        raise ValueError("Explicit authorized repositories are required")
    names, roots = [], {}
    for item in repositories:
        if not isinstance(item, dict) or set(item) != {"id", "path"} or not isinstance(item.get("path"), str):
            raise ValueError("Repository mapping must contain id and path")
        name, root = state.relative_path(item["id"]), Path(item["path"])
        if not root.is_absolute() or ".." in root.parts or name in roots or str(root) in roots.values():
            raise ValueError("Repository mappings must be unique absolute paths")
        names.append(name)
        roots[name] = str(root)
    if not isinstance(rubrics, dict) or set(rubrics) != set(names):
        raise ValueError("Every repository needs its independently selected review rubric")
    passes = {}
    for name in names:
        ids = rubrics[name]
        if (not isinstance(ids, list) or not ids or any(not isinstance(item, str) or not item.strip() for item in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("Invalid review rubric IDs")
        passes[name] = list(ids)
    if (not isinstance(read_policy, dict) or set(read_policy) != {"read_excludes", "inherited_read_policy"}
            or not isinstance(read_policy.get("read_excludes"), dict)):
        raise ValueError("An explicit caller-owned read policy is required")
    required = {"schema_version", "source_sha256", "contract", "scopes"}
    if (not isinstance(proposal, dict) or not required <= set(proposal) or set(proposal) - required - {"slicing", "slicing_required"}
            or proposal.get("schema_version") != 1 or not isinstance(proposal.get("contract"), dict)
            or not isinstance(proposal.get("scopes"), dict) or set(proposal["scopes"]) != set(names)):
        raise ValueError("Invalid autonomous setup proposal")
    slicing = proposal.get("slicing", [])
    if (not isinstance(slicing, list) or not all(isinstance(item, str) for item in slicing)
            or len(set(slicing)) != len(slicing) or not set(slicing) <= set(names)):
        raise ValueError("Invalid autonomous slicing selection")
    needed = proposal.get("slicing_required", [])
    if (not isinstance(needed, list) or not all(isinstance(item, str) for item in needed)
            or len(set(needed)) != len(needed) or not set(needed) <= set(slicing)):
        raise ValueError("Invalid required autonomous slicing selection")
    original_bytes = approved_plan if workflow == "ship" else original_request.encode("utf-8")
    if not isinstance(original_bytes, bytes):
        raise ValueError("The approved plan bytes are required")
    if not original_bytes.strip():
        raise ValueError("The approved input must not be empty")
    source_hash = hashlib.sha256(original_bytes).hexdigest()
    if proposal.get("source_sha256") != source_hash:
        raise ValueError("Setup proposal does not match the approved input bytes")
    if workflow == "ship":
        plan = Path(plan_path) if isinstance(plan_path, str) else None
        if plan is None or not plan.is_absolute() or ".." in plan.parts:
            raise ValueError("Ship requires an absolute approved plan path")
    elif plan_path is not None or approved_plan is not None:
        raise ValueError("Fix uses the original user request rather than a plan")
    draft = copy.deepcopy(proposal["contract"])
    if PROTECTED & set(draft) or any(not isinstance(key, str) or key.startswith("_") for key in draft):
        raise ValueError("Setup proposal overrides caller-owned lifecycle fields")
    prerequisites = draft.get("prerequisites", [])
    if isinstance(prerequisites, list) and any(
            isinstance(item, dict) and item.get("autonomous_check") is True and item.get("evidence_paths")
            for item in prerequisites):
        raise ValueError("Autonomous prerequisite cannot predeclare evidence")
    brief = draft.get("acceptance")
    if (workflow == "fix" and isinstance(brief, dict) and "scenario_probes" in brief
            and brief.get("mode") != "scenario-probe"):
        raise ValueError("Scenario probes require scenario-probe mode")
    if draft.get("from_review") or draft.get("slice_schedules") or draft.get("slicer_proposals"):
        raise ValueError("Proposal requires a lifecycle stage not supported by this bootstrap")
    criteria = draft.get("criteria")
    if (not isinstance(criteria, list) or not criteria or not all(isinstance(item, dict) for item in criteria)
            or any(not any(item.get("mandatory") is True and isinstance(item.get("repos"), list)
                           and name in item["repos"] for item in criteria) for name in names)):
        raise ValueError("Every authorized repository needs a mandatory criterion")
    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        if (not isinstance(draft.get(group), dict) or set(draft[group]) != set(names)
                or any(not isinstance(draft[group][name], list) for name in names)):
            raise ValueError("Every authorized repository needs all declared check groups")
    work_items = draft.get("budget_work_items")
    if (not isinstance(work_items, dict) or set(work_items) != set(names)
            or any(not isinstance(item, str) or not item.strip() for item in work_items.values())):
        raise ValueError("Every authorized repository needs a stable budget work item")
    contract = {**draft, "schema_version": 2, "workflow": workflow, "run_id": run.name,
                "repos": names, "repo_paths": roots, "required_passes": passes, "author_rotation": "capsule",
                "read_excludes": copy.deepcopy(read_policy["read_excludes"]),
                "telemetry_policy": dict(POLICY), "autonomy": {"approved_by": "user", "user_authorization": authorization,
                "approved_at": approved_at, "review_fix_limit": 8, "slice_review_fix_limit": 5,
                "gate_fix_limit": 3, "technical_retries": 3, "scope_reconciliation_retries": 2,
                "preflight_recovery_retries": 2, "recovery_retries": 2, "deadline_seconds": 86400,
                "amendment_operation_binding": True, "failed_check_intent_binding": True}}
    if needed:
        contract["autonomous_slicing_required"] = list(needed)
    if read_policy["inherited_read_policy"] is not None:
        contract["inherited_read_policy"] = copy.deepcopy(read_policy["inherited_read_policy"])
    if deadline_at is not None:
        contract["autonomy_deadline_at"] = deadline_at
    if len(names) > 1:
        contract["initialize_all_repos"] = True
    if workflow == "ship":
        contract.update(plan_path=str(plan), approved_snapshot=str(run / "approved-plan.md"), plan_sha256=source_hash)
    policies = state.read_policy_input(contract)
    resolved_roots = [str(state.guard_excluded_paths(Path(root), policies, pinned=True) if policies else Path(root).resolve())
                      for root in roots.values()]
    if len(set(resolved_roots)) != len(resolved_roots) or any(not Path(root).is_dir() for root in resolved_roots):
        raise ValueError("Repository mappings must resolve to distinct existing directories")
    for path in (project, run):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    if workflow == "ship":
        state.guard_excluded_paths(plan, policies, pinned=bool(policies))
    contract_bytes = (json.dumps(contract, sort_keys=True, ensure_ascii=True) + "\n").encode()
    contract_hash = hashlib.sha256(contract_bytes).hexdigest()
    descriptors = {}
    for name in names:
        scope = proposal["scopes"][name]
        if not isinstance(scope, dict) or set(scope) != {"scope", "source_scope", "excludes"}:
            raise ValueError("Each repository needs explicit scope, source scope and exclusions")
        for key in ("scope", "source_scope", "excludes"):
            if not isinstance(scope[key], list):
                raise ValueError("Scope entries must be arrays")
            paths = [state.relative_path(item) for item in scope[key]]
            if len(paths) != len(set(paths)):
                raise ValueError("Scope paths must be unique")
            if key != "excludes":
                for path in paths:
                    state.guard_excluded_paths(Path(roots[name]) / path, policies, scope=True, pinned=bool(policies))
        descriptors[name] = {"schema_version": 1, "run_id": run.name, "repo": name,
                             "contract_sha256": contract_hash, **copy.deepcopy(scope)}
    handoffs.validate_scopes(contract, descriptors, state=state, require=state.require)
    binding = {"schema_version": 1, "project_root": str(project), "run_dir": str(run), "workflow": workflow,
               "description": original_request, "plan_path": str(plan) if workflow == "ship" else None,
               "source_sha256": source_hash, "contract_sha256": contract_hash, "scope_descriptors": descriptors}
    return {"contract": contract, "contract_bytes": contract_bytes, "contract_sha256": contract_hash,
            "scope_descriptors": descriptors, "source_sha256": source_hash, "description": original_request,
            "bootstrap_binding": binding, "bootstrap_sha256": state.digest(binding)}
