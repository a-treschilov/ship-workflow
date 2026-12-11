"""Revalidate run-local agent-operation seals carried by a phase boundary."""

import hashlib
from pathlib import Path
import re


def sealed_paths(contract_path, value, end, *, state, read_policy, require):
    hashes = end.get("agent_operation_artifact_hashes")
    task_path = end.get("agent_operation_path")
    if hashes is None and task_path is None:
        return []
    identifier = end.get("phase_id")
    require(isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_-]+", identifier),
            "Invalid agent operation phase ID")
    directory = Path(contract_path).parent / "operations"
    common = {str(directory / (identifier + suffix)) for suffix in
              ("-dispatch.json", "-task.json", "-role.json", "-intent.json", "-stdout", "-stderr")}
    finished = common | {str(directory / (identifier + "-result.json"))}
    recovered = common | {str(directory / (identifier + "-process.json")),
                          str(directory / (identifier + "-process-end.json"))}
    require(isinstance(hashes, dict) and set(hashes) in (finished, recovered)
            and task_path == str(directory / (identifier + "-task.json")),
            "Invalid agent operation artifact seals")
    policies = read_policy(value)
    for path, expected in hashes.items():
        guarded = state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
        with state.capture_open(guarded) as handle:
            actual = hashlib.file_digest(handle, "sha256").hexdigest()
        require(actual == expected, "Agent operation artifact changed")
    return sorted(hashes)
