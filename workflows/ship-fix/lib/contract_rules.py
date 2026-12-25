"""Validation of contract checks, prerequisites and acceptance criteria."""

from pathlib import Path
from functools import lru_cache
import importlib.util
import re


@lru_cache(maxsize=1)
def recovery_probe():
    spec = importlib.util.spec_from_file_location("ship_contract_recovery_probe",
                                                  Path(__file__).with_name("recovery_probe.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def is_autonomous_prerequisite(entry):
    """Distinguish autonomous declarations from historical evidence-bearing metadata."""
    return (isinstance(entry, dict) and entry.get("autonomous_check") is True
            and not entry.get("evidence_paths"))


def validate_contract_criteria(value, repos, *, state, unique_ids):
    """Validate frozen acceptance criteria and return their identifiers."""
    require = state.require
    ids = unique_ids(value.get("criteria"), "criteria")
    require(ids, "Acceptance criteria cannot be empty")
    for criterion in value["criteria"]:
        require(criterion.get("kind") in {"static", "empirical"}, "Invalid criterion kind")
        require(type(criterion.get("mandatory")) is bool, "Criterion needs mandatory flag")
        require(
            isinstance(criterion.get("repos"), list)
            and criterion["repos"]
            and set(criterion["repos"]) <= set(repos),
            "Invalid criterion repos",
        )
        if "assessment_repo" in criterion:
            owner = criterion["assessment_repo"]
            require(
                criterion["mandatory"] and len(set(criterion["repos"])) > 1,
                "Deferred assessment requires a mandatory cross-repo criterion",
            )
            require(
                owner in criterion["repos"] and owner == max(criterion["repos"], key=repos.index),
                "Deferred assessment must belong to the last participating repo",
            )
        for field in ("requirement", "source", "verification", "environment", "data_scope"):
            state.text(criterion.get(field), field)
    for criterion in value["criteria"]:
        if "assessment_repo" in criterion:
            for participant in criterion["repos"]:
                require(
                    any(
                        c.get("mandatory") and c.get("repos") == [participant] and "assessment_repo" not in c
                        for c in value["criteria"]
                    ),
                    f"Deferred cross-repo criterion needs a local criterion for {participant}",
                )
    return ids


def validate_fix_amendment_criteria(value, criteria, *, state, unique_ids):
    """Validate additional mandatory criteria without changing the frozen contract."""
    require = state.require
    identifiers = unique_ids(criteria, "amendment criteria")
    require(identifiers, "Amendment needs at least one criterion")
    existing = {item["id"] for item in value["criteria"]}
    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        for checks in value[group].values():
            existing.update(item["id"] for item in checks)
    existing.update(item["id"] for item in value.get("prerequisites", []))
    require(not identifiers & existing, "Amendment criterion IDs already exist")
    repos = value["repos"]
    for criterion in criteria:
        require(criterion.get("mandatory") is True, "Amendment criteria must be mandatory")
        require(criterion.get("kind") in {"static", "empirical"}, "Invalid amendment criterion kind")
        participants = criterion.get("repos")
        require(
            isinstance(participants, list)
            and participants
            and len(participants) == len(set(participants))
            and set(participants) <= set(repos),
            "Invalid amendment criterion repos",
        )
        for field in ("requirement", "source", "verification", "environment", "data_scope"):
            state.text(criterion.get(field), "amendment criterion " + field)
        if "assessment_repo" in criterion:
            require(
                len(participants) > 1
                and criterion["assessment_repo"] in participants
                and criterion["assessment_repo"] == max(participants, key=repos.index),
                "Amendment assessment must belong to the last participating repo",
            )
            for participant in participants:
                require(
                    any(
                        item.get("mandatory")
                        and item.get("repos") == [participant]
                        and "assessment_repo" not in item
                        for item in [*value["criteria"], *criteria]
                    ),
                    f"Deferred amendment criterion needs a local criterion for {participant}",
                )


def validate_contract_checks(
    value, repos, ids, *, state, unique_ids, store_file, guard_path, require_local_mode, check_command
):
    """Validate declared checks, prerequisites and review passes for the included repos."""
    require = state.require

    def validate_check(entry):
        require(entry.get("kind") in {"static", "empirical"}, "Invalid check kind")
        state.text(entry.get("verification"), "check verification")
        if "recovery_probe" in entry and "recovery_retries" in (value.get("autonomy") or {}):
            require(value.get("autonomy") is not None and entry["kind"] == "empirical",
                    "Recovery probe requires an autonomous empirical check")
            recovery_probe().validate(entry["recovery_probe"])
        inputs = entry.get("input_paths", [])
        require(isinstance(inputs, list), "Invalid check input_paths")
        for input_path in inputs:
            require(isinstance(input_path, str) and Path(input_path).is_absolute(),
                    "Check input path must be absolute")
        require(len(inputs) == len(set(inputs)), "Duplicate check input_paths")
        external = entry.get("external_input_stores", {})
        require(isinstance(external, dict) and set(external) <= set(inputs), "Invalid external_input_stores")
        if external:
            require((entry["kind"] == "empirical" and ("argv" in entry or "command" in entry))
                    or (entry["kind"] == "static" and value.get("autonomy") is not None),
                    "STORE check inputs require an executable check or autonomous static inspection")
        for input_path, name in external.items():
            store_file(value, input_path, name)
        if value.get("external_stores"):
            for input_path in set(inputs) - external.keys():
                guard_path(input_path, value)
                require_local_mode(input_path, value)
        if entry["kind"] == "empirical":
            require(("command" in entry) != ("argv" in entry), "Check needs exactly one of command or argv")
            if "argv" in entry:
                argv = entry["argv"]
                require(isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv),
                        "Check argv must be a non-empty list of non-empty strings")
            require(not re.search(r"<[^>]+>", check_command(entry)), "Unresolved command placeholder")

    for group in ("required_gates", "pre_review_checks", "preflight_checks"):
        require(set(value.get(group, {})) == set(repos), f"Missing repo in {group}")
        for repo in repos:
            entries = value[group][repo]
            unique_ids(entries, group)
            require(entries, f"Empty {group} for {repo}; declare justified inspection when no runner exists")
            for entry in entries:
                require(group != "preflight_checks" or "recovery_probe" not in entry
                        or "recovery_retries" not in (value.get("autonomy") or {}),
                        "Recovery probe is unavailable for preflight")
                validate_check(entry)
    for repo in repos:
        all_checks = [
            x for g in ("required_gates", "pre_review_checks", "preflight_checks") for x in value[g][repo]
        ]
        require(len({x["id"] for x in all_checks}) == len(all_checks), "Check IDs overlap")
        require(not ids & {x["id"] for x in all_checks}, "Check/criterion IDs overlap")
    unique_ids(value.get("prerequisites", []), "prerequisites")
    for entry in value.get("prerequisites", []):
        require(entry.get("kind") in {"static", "empirical"}, "Invalid prerequisite kind")
        require(entry.get("repo") in repos, "Prerequisite needs an included repo")
        state.text(entry.get("verification"), "prerequisite verification")
        if is_autonomous_prerequisite(entry):
            require(value.get("autonomy") is not None, "Autonomous prerequisite requires autonomy")
            require("recovery_probe" not in entry or "recovery_retries" not in (value.get("autonomy") or {}),
                    "Recovery probe is unavailable for prerequisites")
            require(entry["id"] not in ids and all(entry["id"] != check["id"]
                    for group in ("required_gates", "pre_review_checks", "preflight_checks")
                    for check in value[group][entry["repo"]]), "Autonomous prerequisite ID overlaps")
            validate_check(entry)
        else:
            require(entry.get("evidence_paths"), "Prerequisite requires proof")
    require(isinstance(value.get("cross_repo_contracts", []), list), "Invalid cross-repo contracts")
    for item in value.get("cross_repo_contracts", []):
        require(item.get("criterion_id") in ids, "Cross-repo contract must reference a criterion")
    for repo in repos:
        passes = value.get("required_passes", {}).get(repo)
        require(isinstance(passes, list) and len(set(passes)) == len(passes), "Missing required passes")
        for item in passes:
            state.text(item, "rubric pass")


def validate_autonomy(value, *, state, require):
    if "autonomy" not in value:
        require("autonomy_deadline_at" not in value, "Autonomous deadline requires authorization")
        return
    policy = value["autonomy"]
    fields = {"approved_by", "user_authorization", "approved_at", "review_fix_limit", "slice_review_fix_limit",
              "gate_fix_limit", "technical_retries", "deadline_seconds"}
    optional = {"scope_reconciliation_retries", "preflight_recovery_retries", "recovery_retries",
                "amendment_operation_binding", "failed_check_intent_binding"}
    require(isinstance(policy, dict) and fields <= set(policy) <= fields | optional,
            "Invalid autonomy authorization")
    require(policy.get("approved_by") == "user", "Autonomy requires user authorization")
    state.text(policy.get("user_authorization"), "autonomy user authorization")
    state.timestamp(policy.get("approved_at"))
    for field in ("review_fix_limit", "slice_review_fix_limit", "gate_fix_limit", "technical_retries"):
        require(type(policy.get(field)) is int and policy[field] >= 0, f"Invalid autonomy {field}")
    if "scope_reconciliation_retries" in policy:
        require(type(policy["scope_reconciliation_retries"]) is int and policy["scope_reconciliation_retries"] >= 0,
                "Invalid autonomy scope_reconciliation_retries")
    if "preflight_recovery_retries" in policy:
        require(type(policy["preflight_recovery_retries"]) is int and policy["preflight_recovery_retries"] >= 0,
                "Invalid autonomy preflight_recovery_retries")
    if "recovery_retries" in policy:
        require(type(policy["recovery_retries"]) is int and policy["recovery_retries"] >= 0,
                "Invalid autonomy recovery_retries")
    if "amendment_operation_binding" in policy:
        require(policy["amendment_operation_binding"] is True, "Invalid autonomy amendment_operation_binding")
    if "failed_check_intent_binding" in policy:
        require(policy["failed_check_intent_binding"] is True, "Invalid autonomy failed_check_intent_binding")
    require(type(policy.get("deadline_seconds")) is int and policy["deadline_seconds"] > 0,
            "Invalid autonomy deadline_seconds")
    if "autonomy_deadline_at" in value:
        deadline = state.timestamp(value["autonomy_deadline_at"])
        require(deadline >= state.timestamp(policy["approved_at"]),
                "Autonomous deadline precedes authorization")


def validate_contract_header(value, path, *, state, require, version):
    """Validate the contract identity, repositories and declared read exclusions."""
    require(value.get("schema_version") == version, "Expected workflow contract v2")
    require(value.get("workflow") in {"ship", "fix"}, "Invalid workflow")
    state.relative_path(value.get("run_id"))
    require(path.parent.name == value["run_id"], "Contract/run directory mismatch")
    validate_autonomy(value, state=state, require=require)
    if "telemetry_policy" in value:
        policy = value["telemetry_policy"]
        require(isinstance(policy, dict), "telemetry_policy must be an object")
        require(type(policy.get("repair_phase_required")) is bool,
                "telemetry_policy.repair_phase_required must be boolean")
        for flag in ("end_reason_required", "run_local_seals", "agent_review_required", "agent_implementation_required",
                     "agent_repair_required", "agent_gate_repair_required", "agent_checker_required", "agent_plan_gap_required",
                     "local_input_binding_required", "agent_deliverable_binding_required", "agent_handoff_binding_required",
                     "non_git_inventory_required", "cross_repo_checker_binding_required", "agent_slice_implementation_required"):
            require(type(policy.get(flag, False)) is bool, f"telemetry_policy.{flag} must be boolean")
        if policy.get("agent_plan_gap_required"):
            require(policy.get("repair_phase_required") and policy.get("agent_checker_required") is True,
                    "Bound plan-gap repair requires repair telemetry and an operation-bound checker")
        if policy.get("agent_deliverable_binding_required"):
            require(policy.get("agent_checker_required") is True,
                    "Bound checker deliverables require an operation-bound checker")
        if policy.get("cross_repo_checker_binding_required"):
            require(policy.get("agent_checker_required") is True,
                    "Cross-repository checker bindings require an operation-bound checker")
        if policy.get("agent_handoff_binding_required"):
            require(policy.get("agent_implementation_required") is True,
                    "Bound repository handoffs require an operation-bound implementer")
        if policy.get("agent_slice_implementation_required"):
            require(policy.get("agent_implementation_required") is True and policy.get("agent_review_required") is True,
                    "Bound slice implementation requires operation-bound implementer and reviewer policies")
    # Absent means resume (legacy behaviour): repairs go to the same author session.
    require(value.get("author_rotation", "resume") in {"capsule", "resume"}, "author_rotation must be capsule or resume")
    repos = value.get("repos")
    require(isinstance(repos, list) and repos and len(set(repos)) == len(repos), "Invalid repos")
    for repo in repos:
        state.relative_path(repo)
        root = value.get("repo_paths", {}).get(repo)
        require(isinstance(root, str) and Path(root).is_absolute(),
                f"Missing absolute repo path: {repo}")
    read_excludes = value.get("read_excludes", {})
    require(isinstance(read_excludes, dict) and set(read_excludes) <= set(repos), "Invalid read_excludes")
    for paths in read_excludes.values():
        require(isinstance(paths, list) and len(paths) == len(set(paths)), "Invalid read_excludes paths")
        for excluded_path in paths:
            state.relative_path(excluded_path)
    return repos
