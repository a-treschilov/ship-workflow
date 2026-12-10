"""Bound unexpected bootstrap exceptions without creating a lifecycle run."""

from datetime import datetime, timezone
from pathlib import Path
import os
import re


def record(config, revision, feedback, error, *, state, journal, find_directory, limit=3):
    if not isinstance(config, dict) or type(revision) is not int or revision < 0 or type(limit) is not int or limit < 0:
        raise ValueError("Invalid bootstrap recovery input")
    project = Path(config["project"])
    if not project.is_absolute() or ".." in project.parts:
        raise ValueError("Invalid bootstrap project")
    roots = {item["id"]: item["path"] for item in config["repositories"]}
    read_policy = config["read_policy"]
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy.get("inherited_read_policy") is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    repositories = []
    for item in config["repositories"]:
        path = state.guard_excluded_paths(Path(item["path"]), policies, pinned=bool(policies))
        repositories.append({"id": item["id"], "path": str(path if policies else path.resolve())})
    source_path = config.get("plan_path")
    if source_path is not None:
        path = state.guard_excluded_paths(Path(source_path), policies, pinned=bool(policies))
        source_path = str(path if policies else path.parent.resolve() / path.name)
    context = {"workflow": config["workflow"], "original_request": config["request"],
               "source_path": source_path, "repositories": repositories}
    directory = find_directory(project, context, policies)
    state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    config_path = state.guard_excluded_paths(directory / "bootstrap-config.json", policies, pinned=bool(policies))
    saved, config_hash = journal.read(config_path)
    if saved != config:
        raise ValueError("Bootstrap recovery configuration changed")
    anchor = {"config_sha256": config_hash, "context_sha256": config["context_sha256"], "revision": revision,
              "feedback_sha256": state.digest(feedback) if feedback is not None else None}
    anchor_hash = state.digest(anchor)
    output = directory / "recovery" / anchor_hash
    state.guard_excluded_paths(output, policies, scope=True, pinned=bool(policies))
    with state.open_directory(output, create=True) as fd:
        names = sorted(os.listdir(fd))
    matches = []
    for name in names:
        if re.fullmatch(r"\.operation-[0-9a-f]{32}\.tmp", name):
            continue
        matched = re.fullmatch(r"attempt-([1-9][0-9]*)\.json", name)
        if not matched:
            raise ValueError("Unexpected bootstrap recovery artifact")
        matches.append((int(matched.group(1)), output / name))
    matches.sort()
    if [number for number, _ in matches] != list(range(1, len(matches) + 1)):
        raise ValueError("Bootstrap recovery history has a gap")
    previous_hash = previous_time = None
    for number, path in matches:
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
        item, digest = journal.read(path)
        if (not isinstance(item, dict) or set(item) != {"schema_version", "anchor", "anchor_sha256", "attempt",
                "previous_sha256", "exception_type", "message", "at"} or item.get("schema_version") != 1
                or item.get("anchor") != anchor or item.get("anchor_sha256") != anchor_hash
                or item.get("attempt") != number or item.get("previous_sha256") != previous_hash
                or not isinstance(item.get("message"), str) or len(item["message"]) > 4000
                or not isinstance(item.get("exception_type"), str) or not item["exception_type"]):
            raise ValueError("Bootstrap recovery history changed")
        at = state.timestamp(item["at"])
        if at > datetime.now(timezone.utc) or (previous_time is not None and at < previous_time):
            raise ValueError("Bootstrap recovery chronology changed")
        previous_time, previous_hash = at, digest
    number = len(matches) + 1
    path = output / ("attempt-" + str(number) + ".json")
    state.guard_excluded_paths(path, policies, pinned=bool(policies))
    message = str(error).strip() or type(error).__name__
    entry = {"schema_version": 1, "anchor": anchor, "anchor_sha256": anchor_hash, "attempt": number,
             "previous_sha256": previous_hash, "exception_type": type(error).__module__ + "." + type(error).__qualname__,
             "message": message[:4000], "at": datetime.now(timezone.utc).isoformat()}
    if journal.file_sha256(config_path) != config_hash:
        raise ValueError("Bootstrap recovery configuration changed")
    journal.publish(path, entry)
    if journal.file_sha256(config_path) != config_hash:
        raise ValueError("Bootstrap recovery configuration changed")
    return {"status": "running" if number <= limit else "blocked", "stage": "bootstrap-recovery",
            "reason": message if number > limit else "Retrying bootstrap step after: " + message,
            "bootstrap_recovery_path": str(path), "bootstrap_retries_used": min(number, limit), "bootstrap_retries_limit": limit}
