"""Revalidate the failed check immediately before attribution worker execution."""

import json
from pathlib import Path
import re


def preflight(contract_path, identifier, task, *, journal, runtime):
    contract = Path(contract_path)
    prompt = task.get("prompt") if isinstance(task, dict) else None
    marker = "RESULT_MODE=failed-check-attribution\n"
    delimiter = "\nInputs (JSON):\n"
    if not isinstance(prompt, str) or marker not in prompt or delimiter not in prompt:
        raise ValueError("Attribution task has no bound failed-check input")
    try:
        inputs = json.loads(prompt.rsplit(delimiter, 1)[1])
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid attribution task inputs") from error
    if not isinstance(inputs, dict) or inputs.get("contract_path") != str(contract):
        raise ValueError("Attribution task selects another contract")
    state_sha, failed_id, stage = inputs.get("state_sha256"), inputs.get("failed_phase"), inputs.get("stage")
    failures, hashes = inputs.get("failure_evidence"), inputs.get("artifact_hashes")
    if (not isinstance(state_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", state_sha)
            or stage not in {"pre-review", "gates"} or not isinstance(failed_id, str)
            or not re.fullmatch(r"auto-" + re.escape(stage) + "-" + state_sha + r"(?:-retry-[1-9][0-9]*)?", failed_id)
            or not isinstance(failures, dict) or not failures or not isinstance(hashes, dict)):
        raise ValueError("Invalid attribution failed-check binding")
    expected_id = "auto-slice-check-attribution-" + state_sha + "-" + runtime.state.digest(
        {"phase": failed_id, "failures": failures})
    if identifier != expected_id or task.get("id") != identifier:
        raise ValueError("Attribution operation does not match the failed check")
    operations = contract.parent / "operations"
    suffixes = (".lock", "-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr",
                "-worker-request.json", "-worker-binding.json", "-handoff-complete.json", "-handoff-failure.json")
    paths = [operations, *(operations / (failed_id + suffix) for suffix in suffixes)]
    runtime.guard(contract, paths)
    result_path = operations / (failed_id + "-result.json")
    expected_sha = hashes.get(str(result_path))
    if not isinstance(expected_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha):
        raise ValueError("Attribution task does not seal a confirmed failed-check result")
    observed = journal.inspect_current(operations, failed_id)
    if (not isinstance(observed, dict) or observed.get("status") != "finished"
            or observed.get("binding_status") == "unverified" or not isinstance(observed.get("result"), dict)
            or type(observed["result"].get("exit_code")) is not int or observed["result"]["exit_code"] != 1):
        raise ValueError("Failed check requires a confirmed failure before attribution execution")
    result, digest = journal.read(result_path)
    if result != observed["result"] or digest != expected_sha:
        raise ValueError("Failed check result changed before attribution execution")
