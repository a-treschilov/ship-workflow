"""Audit confirmed pre-intent retries for an attributed slice author."""

import importlib.util
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_failed_check_retry_" + name,
                                                  Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def identifier(checkpoint_sha, attempt):
    if (not isinstance(checkpoint_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", checkpoint_sha)
            or type(attempt) is not int or attempt < 0):
        raise ValueError("Invalid failed-check retry identity")
    return "auto-slice-failed-check-" + checkpoint_sha + ("-retry-" + str(attempt) if attempt else "")


def attempt_number(phase_id, checkpoint_sha):
    base = identifier(checkpoint_sha, 0)
    if phase_id == base:
        return 0
    match = re.fullmatch(re.escape(base) + r"-retry-([1-9][0-9]*)", phase_id or "")
    if match is None:
        raise ValueError("Failed-check retry differs from its checkpoint")
    return int(match.group(1))


def full_source(contract, value, repo, slice_id, phase_id, checkpoint_sha, start, *, workflow):
    scope = load("slice_repo_scope_reconciliation")
    non_git = start.get("slice_integration_inventory")
    git = start.get("slice_git_integration_inventory")
    workflow.require((non_git is None) != (git is None),
                     "Failed-check attempt lacks a unique full source observation")
    seals = []
    if git is not None:
        inventory = load("git_slice_inventory")
        full = inventory.verify_observation(git, value, repo, slice_id, phase_id, contract,
                                            checkpoint_sha, workflow=workflow)
        genesis = inventory.genesis(contract, value, repo, workflow=workflow)
        seals.append(genesis["path"])
        if genesis.get("baselines"):
            seals.append(genesis["baselines"]["path"])
    else:
        full = scope.verify_observation(non_git, value, repo, slice_id, phase_id,
                                        workflow.guarded_sha(contract, value), checkpoint_sha, workflow=workflow)
    return full, seals, git is not None


def verify_retry_start(contract, value, repo, slice_id, phase_id, checkpoint_sha, start, prior, *, workflow, live):
    """Keep the next attempt's full source equal to the last retired attempt."""
    if prior["full_source"] is None:
        return []
    full, seals, is_git = full_source(contract, value, repo, slice_id, phase_id, checkpoint_sha, start, workflow=workflow)
    workflow.require(workflow.state.same_source(prior["full_source"], full, workflow.repo_read_excludes(value, repo)),
                     "Failed-check source changed after the retired attempt")
    if live:
        current = (load("git_slice_inventory").capture(value, repo, workflow=workflow) if is_git
                   else workflow.capture_non_git_inventory(value, repo))
        workflow.require(workflow.state.same_source(full, current, workflow.repo_read_excludes(value, repo)),
                         "Failed-check source changed before retry dispatch")
    return seals


def validate_prior(contract, value, repo, slice_id, checkpoint_path, checkpoint_sha, checkpoint, count, *,
                   workflow, journal, agent, live=True, allow_exhausted=False):
    """Accept only attempts independently retired before the worker recorded intent."""
    limit = value.get("autonomy", {}).get("technical_retries")
    workflow.require(type(limit) is int and limit >= 0 and type(count) is int
                     and 0 <= count <= limit + (1 if allow_exhausted else 0),
                     "Failed-check technical retry budget exceeded")
    workflow.require(workflow.guarded_sha(checkpoint_path, value) == checkpoint_sha,
                     "Failed-check retry checkpoint changed")
    initial = workflow.manifest(value, repo, checkpoint["start_manifest"])
    names = workflow.source_names(value, repo)
    prior_marker = None
    previous_full = None
    seals = []
    for attempt in range(count):
        phase_id = identifier(checkpoint_sha, attempt)
        retirement = load("slice_plan_gap_preintent")
        marker, *_ = retirement.paths(contract, phase_id)
        workflow.guard_path(marker, value)
        workflow.require(workflow.guarded_exists(marker, value), "Failed-check retry lacks retirement evidence")
        paths = retirement.validate(contract, value, repo, slice_id, phase_id, checkpoint_path, checkpoint_sha,
                                    workflow=workflow, journal=journal, agent=agent, live=live)
        operations = Path(contract).parent / "operations"
        for suffix in ("-intent.json", "-result.json", "-process.json", "-process-end.json"):
            path = operations / (phase_id + suffix)
            workflow.guard_path(path, value)
            workflow.require(not workflow.guarded_exists(path, value),
                             "Retired failed-check attempt has operation evidence")
        start_path = Path(contract).parent / "telemetry" / (phase_id + "-start.json")
        start = workflow.guarded_load(start_path, value)
        source = start.get("repair_source", {}).get("manifest")
        workflow.require(isinstance(source, dict) and start.get("phase_id") == phase_id
                         and start.get("event") == "phase-start" and start.get("repo") == repo
                         and start.get("slice_id") == slice_id and start.get("agent_id") == checkpoint["author_agent_id"]
                         and start.get("integration_checkpoint_path") == str(checkpoint_path)
                         and start.get("integration_checkpoint_sha256") == checkpoint_sha
                         and workflow.timestamp(checkpoint["at"]) <= workflow.timestamp(start["at"]),
                         "Retired failed-check attempt differs from its checkpoint")
        scope = load("slice_repo_scope_reconciliation")
        scope.match_scoped(initial, source, names, workflow=workflow)
        full, inventory_seals, _ = full_source(contract, value, repo, slice_id, phase_id, checkpoint_sha, start,
                                                workflow=workflow)
        seals.extend(inventory_seals)
        scope.match_scoped(full, source, names, workflow=workflow)
        if previous_full is not None:
            workflow.require(workflow.state.same_source(previous_full, full, workflow.repo_read_excludes(value, repo)),
                             "Failed-check source changed between retired attempts")
        previous_full = full
        task_path = Path(contract).parent / "tasks" / (phase_id + ".json")
        auth = load("slice_failed_check_authorization").verify_historical(
            contract, repo, checkpoint["authorization_path"], checkpoint["authorization_sha256"])
        expected = load("slice_failed_check_dispatch").task_for(
            contract, value, repo, slice_id, phase_id, checkpoint_path, checkpoint_sha, auth, workflow=workflow)
        workflow.require(workflow.guarded_load(task_path, value) == expected,
                         "Retired failed-check task changed")
        task = agent.load_task(Path(contract).parent / "operations", phase_id, check_live_role=False)
        if prior_marker is not None:
            reference = load("agent_repair_retry").reference_marker(
                {"path": str(prior_marker), "sha256": workflow.guarded_sha(prior_marker, value)})
            workflow.require(task.get("prompt", "").splitlines().count(reference) == 1,
                             "Retired failed-check attempt omits its predecessor")
        seals.extend(paths)
        prior_marker = marker
    return {"sealed_paths": sorted(set(seals)), "technical_used": min(count, limit),
            "technical_remaining": max(0, limit - count),
            "full_source": previous_full}
