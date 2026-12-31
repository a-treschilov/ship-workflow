"""Validate durable controller handoff evidence for check operations."""

import hashlib
import json
from pathlib import Path
import re


def seals(contract, value, identifier, *, workflow, intent_sha256=None, contract_sha256=None, predispatch=False):
    """Validate and hash the same captured bytes for a new handoff."""
    contract = Path(contract)
    directory = contract.parent / "operations"
    intent_path, request_path, binding_path, completed_path, failed_path = [directory / (identifier + suffix)
        for suffix in ("-intent.json", "-worker-request.json", "-worker-binding.json",
                       "-handoff-complete.json", "-handoff-failure.json")]
    policies = workflow.read_policy(value)
    def capture(path, *, parse=True):
        workflow.guard_path(path, value)
        guarded = workflow.state.guard_excluded_paths(path, policies, pinned=bool(policies))
        if not policies:
            guarded = guarded.resolve()
        with workflow.state.capture_open(guarded) as handle:
            data = handle.read()
        return (json.loads(data) if parse else None), hashlib.sha256(data).hexdigest()
    intent, captured_intent_sha = capture(intent_path)
    workflow.require(intent_sha256 is None or captured_intent_sha == intent_sha256, "Check operation intent changed")
    workflow.require(isinstance(intent, dict), "Invalid check operation intent")
    if "binding_handoff_required" not in intent:
        workflow.require("worker_binding_sha256" not in intent,
                         "Bound check intent lacks its required handoff")
        return {}
    for path in (request_path, binding_path, completed_path, failed_path):
        workflow.guard_path(path, value)
    workflow.require(intent.get("binding_handoff_required") is True
                     and not workflow.guarded_exists(failed_path, value), "Check operation handoff failed")
    workflow.require(all(workflow.guarded_exists(path, value) for path in (request_path, binding_path)),
                     "Check operation handoff is not confirmed")
    request, request_hash = capture(request_path)
    binding, binding_hash = capture(binding_path)
    completion_exists = workflow.guarded_exists(completed_path, value)
    workflow.require(completion_exists or predispatch, "Check operation handoff is not confirmed")
    completed, completed_hash = capture(completed_path) if completion_exists else (None, None)
    predispatch_hashes = {}
    if not completion_exists:
        result_path, stdout, stderr, process, process_end = [directory / (identifier + suffix) for suffix in
            ("-result.json", "-stdout", "-stderr", "-process.json", "-process-end.json")]
        for path in (result_path, stdout, stderr, process, process_end):
            workflow.guard_path(path, value)
        workflow.require(not workflow.guarded_exists(process, value) and not workflow.guarded_exists(process_end, value),
                         "Pre-dispatch failure has process evidence")
        result_record, result_hash = capture(result_path)
        _, stdout_hash = capture(stdout, parse=False)
        _, stderr_hash = capture(stderr, parse=False)
        empty = hashlib.sha256(b"").hexdigest()
        workflow.require(isinstance(result_record, dict) and result_record.get("schema_version") == 1
                         and result_record.get("id") == identifier
                         and result_record.get("intent_sha256") == captured_intent_sha
                         and result_record.get("exit_code") is None
                         and isinstance(result_record.get("error"), str)
                         and result_record["error"].startswith("Agent preflight failed: ")
                         and result_record.get("stdout_sha256") == stdout_hash == empty
                         and result_record.get("stderr_sha256") == stderr_hash == empty,
                         "Pre-dispatch failure is not confirmed")
        predispatch_hashes = {str(result_path): result_hash, str(stdout): stdout_hash, str(stderr): stderr_hash}
    actual_contract_sha = workflow.guarded_sha(contract, value)
    workflow.require(contract_sha256 is None or actual_contract_sha == contract_sha256, "Check operation contract changed")
    workflow.require(isinstance(binding, dict)
                     and set(binding) == {"schema_version", "id", "contract_path", "contract_sha256", "binding_sha256"}
                     and binding.get("schema_version") == 1 and binding.get("id") == identifier
                     and binding.get("contract_path") == str(contract)
                     and binding.get("contract_sha256") == actual_contract_sha
                     and all(isinstance(binding.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", binding[key])
                             for key in ("contract_sha256", "binding_sha256")),
                     "Invalid check operation controller binding")
    workflow.require(isinstance(request, dict) and request.get("worker_binding_sha256") == binding_hash
                     and intent.get("worker_binding_sha256") == binding_hash
                     and (not completion_exists or completed == {"schema_version": 1, "id": identifier,
                         "intent_sha256": captured_intent_sha, "binding_sha256": binding["binding_sha256"]}),
                     "Check operation handoff binding differs")
    result = {str(request_path): request_hash, str(binding_path): binding_hash, **predispatch_hashes}
    has_lock = "worker_lock_sha256" in request or "worker_lock_sha256" in intent
    if has_lock:
        lock_path = directory / (identifier + "-worker-lock.json")
        lock, lock_hash = capture(lock_path)
        workflow.require(identifier.startswith("auto-preflight-")
                         and isinstance(lock, dict)
                         and set(lock) == {"schema_version", "id", "lock", "anchor", "contract_sha256", "device", "inode"}
                         and type(lock.get("schema_version")) is int and lock["schema_version"] == 1
                         and lock.get("id") == identifier and lock.get("lock") == identifier + ".lock"
                         and lock.get("anchor") == identifier + "-worker-lock"
                         and lock.get("contract_sha256") == actual_contract_sha
                         and type(lock.get("device")) is int and type(lock.get("inode")) is int
                         and request.get("worker_lock_sha256") == intent.get("worker_lock_sha256") == lock_hash,
                         "Check operation worker lock binding differs")
        result[str(lock_path)] = lock_hash
    if completion_exists:
        result[str(completed_path)] = completed_hash
    return result


def paths(contract, value, identifier, *, workflow):
    """Return the immutable records for a new handoff, or none for old intents."""
    # A missing handoff is accepted only when seals independently verifies the
    # durable pre-dispatch result and the absence of process evidence.
    return list(seals(contract, value, identifier, workflow=workflow, predispatch=True))
