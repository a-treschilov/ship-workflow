"""Revalidate run-local agent-operation seals carried by a phase boundary."""

import hashlib
import json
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
    bound = {str(directory / (identifier + suffix)) for suffix in ("-worker-request.json", "-worker-binding.json")}
    require(isinstance(hashes, dict) and set(hashes) in (finished, recovered, finished | bound, recovered | bound)
            and task_path == str(directory / (identifier + "-task.json")),
            "Invalid agent operation artifact seals")
    policies = read_policy(value)
    parsed_names = {str(directory / (identifier + suffix)) for suffix in
                    ("-intent.json", "-worker-request.json", "-worker-binding.json")}
    captured = {}
    for path, expected in hashes.items():
        guarded = state.guard_excluded_paths(Path(path), policies, pinned=bool(policies))
        with state.capture_open(guarded) as handle:
            if path in parsed_names:
                content = handle.read()
                captured[path] = content
                actual = hashlib.sha256(content).hexdigest()
            else:
                actual = hashlib.file_digest(handle, "sha256").hexdigest()
        require(actual == expected, "Agent operation artifact changed")
    intent_path = directory / (identifier + "-intent.json")
    intent = json.loads(captured[str(intent_path)])
    require(isinstance(intent, dict) and (("worker_binding_sha256" in intent) == (bound <= set(hashes))),
            "Agent operation worker policy seals differ from its intent")
    if bound <= set(hashes):
        launch_path = directory / (identifier + "-worker-request.json")
        binding_path = str(directory / (identifier + "-worker-binding.json"))
        launch = json.loads(captured[str(launch_path)])
        binding_record = json.loads(captured[binding_path])
        guarded_contract = state.guard_excluded_paths(Path(contract_path), policies, pinned=bool(policies))
        if not policies:
            guarded_contract = guarded_contract.resolve()
        with state.capture_open(guarded_contract) as handle:
            contract_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
        require(isinstance(binding_record, dict)
                and set(binding_record) == {"schema_version", "id", "contract_path", "contract_sha256", "binding_sha256"}
                and binding_record.get("schema_version") == 1 and binding_record.get("id") == identifier
                and binding_record.get("contract_path") == str(contract_path)
                and binding_record.get("contract_sha256") == contract_sha256
                and all(isinstance(binding_record.get(key), str)
                        and re.fullmatch(r"[0-9a-f]{64}", binding_record[key]) for key in ("contract_sha256", "binding_sha256")),
                "Invalid agent operation controller binding")
        require(isinstance(intent, dict) and isinstance(launch, dict)
                and intent.get("worker_binding_sha256") == hashes[binding_path]
                and launch.get("worker_binding_sha256") == hashes[binding_path],
                "Agent operation does not bind its worker policy")
    return sorted(hashes)
