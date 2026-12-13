"""Select a sequential slice action from its validated schedule and history.

This is the decision layer only: it neither dispatches authors nor records
lifecycle events. Callers must acquire the scheduler lock and carry out every
transition through the ordinary evidence-validating workflow helpers. Dispatch
must repeat source checks after acquiring the repository lock.
"""

from pathlib import Path


ACTIONS = {
    None: "implement",
    "implemented": "pre-review",
    "edited-unverified": "pre-review",
    "pre-review-passed": "review",
    "needs-fix": "review-fix",
    "reviewed": "accept",
    "reviewed-with-findings": "accept",
}


def next_action(contract_path, value, repo, *, workflow):
    """Find the first unfinished sequential slice, after auditing every history."""
    contract = Path(contract_path)
    binding = value.get("slice_schedules", {}).get(repo)
    if not isinstance(binding, dict) or not isinstance(binding.get("path"), str):
        raise ValueError("An approved slice schedule is required")
    schedule, plan = workflow.checked_slice_schedule(value, repo, binding["path"])
    groups = plan["groups"]
    if any(len(group) != 1 for group in groups):
        return {"status": "blocked", "reason": "Parallel slice batches require autonomous batch dispatch"}
    items = {item["id"]: item for item in schedule["slices"]}
    current = {}
    slice_cache = {}
    for group in groups:
        identifier = group[0]
        if identifier not in items or identifier in current:
            raise ValueError("Slice execution groups do not match the approved schedule")
        events = workflow.history(contract.parent / repo / "slices" / identifier, value)
        if events:
            workflow.audit_slice_history(str(contract), repo, identifier, strict=True, cache=slice_cache)
            latest = events[-1][2]
            if latest.get("status") == "accepted":
                accepted = latest.get("accepted_files")
                if not isinstance(accepted, dict):
                    raise ValueError("Accepted slice lacks its source bindings")
                previous_source = workflow.event_manifest(value, repo, latest)
                current_source = workflow.state.capture(value["repo_paths"][repo], sorted(accepted),
                    latest.get("excludes", []), workflow.repo_read_excludes(value, repo),
                    policies=workflow.read_policy(value))
                names = workflow.source_names(value, repo)
                actual = names.files(current_source["files"])
                if (current_source.get("head") != previous_source.get("head")
                        or any(actual.get(names.key(path), workflow.state.MISSING) != content
                               for path, content in accepted.items())):
                    raise ValueError("Accepted slice source changed before dispatch")
        current[identifier] = events[-1][2].get("status") if events else None
    if set(current) != set(items):
        raise ValueError("Slice execution groups omit an approved slice")
    for group in groups:
        identifier = group[0]
        status = current[identifier]
        if status == "accepted":
            continue
        if status in {"blocked", "capped"}:
            return {"status": "blocked", "slice_id": identifier,
                    "reason": "Slice lifecycle is " + status}
        if status not in ACTIONS:
            raise ValueError("Unknown slice lifecycle status")
        return {"status": "ready", "slice_id": identifier, "action": ACTIONS[status]}
    return {"status": "ready", "action": "slice-gate"}
