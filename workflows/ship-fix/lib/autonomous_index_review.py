"""Classify staged archive references with an independent, recorded checker."""

import importlib.util
import hashlib
import json
from pathlib import Path
import re


def load(name):
    spec = importlib.util.spec_from_file_location("ship_index_review_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
selection = load("archive_index_selection")
index_files = load("archive_indexes")
phase, workflow, journal = review.phase, review.workflow, review.journal
runtime = phase.agent_operation.runtime_access


def context_for(contract, value, certificate_hash, preparation_path, inventory_path, inventory_hash):
    return {"CONTRACT_PATH": str(contract), "CERTIFICATE_SHA256": certificate_hash,
            "PREPARATION_PATH": str(preparation_path),
            "PREPARATION_SHA256": index_files.pinned_sha(preparation_path, state=workflow.state),
            "INVENTORY_PATH": str(inventory_path), "INVENTORY_SHA256": inventory_hash,
            "READ_POLICY": [{"root": root, "excludes": list(paths)} for root, paths in workflow.read_policy(value)]}


def marker(context):
    return "INDEX_BINDING_JSON=" + json.dumps(context, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def prompt_for(context, contract, identifier):
    return ("RESULT_MODE=archive-index-selection\nIndependently inspect every document in the bound inventory. "
            "Use each immutable baseline and proposed preview, not mutable live files. Classify each candidate as "
            "update only when it is an actual referring index and its preview changes only links to the moved plan; "
            "ignore only when it is not an index requiring an update; otherwise use unresolved. Never infer that an "
            "ambiguous or unreadable document is safe to ignore. Return JSON with schema_version 1, inventory_sha256, "
            "whole_inventory_inspected true, and documents containing exactly one {path, before_sha256, decision, reason} "
            "per candidate. Read only; do not edit files. If unable to inspect, return {status: blocked, reason: ...}.\n"
            "Invoke each workflow helper alone from the project root as "
            "python3 -I -B .agents/workflows/ship-fix/scripts/<script>.py ...; no cd, assignments, "
            "substitution, heredoc, pipe, redirection or command chaining.\n"
            "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n" + marker(context) + "\n"
            + "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                         ensure_ascii=True, separators=(",", ":")) + "\n")


def recorded_context(prompt):
    if not isinstance(prompt, str) or not prompt.startswith("RESULT_MODE=archive-index-selection\n"):
        raise ValueError("Invalid recorded archive index task")
    lines = [line.removeprefix("INDEX_BINDING_JSON=") for line in prompt.splitlines()
             if line.startswith("INDEX_BINDING_JSON=")]
    if len(lines) != 1:
        raise ValueError("Archive index task lacks a unique binding")
    try:
        result = json.loads(lines[0])
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid archive index task binding") from error
    if not isinstance(result, dict) or marker(result) != "INDEX_BINDING_JSON=" + lines[0]:
        raise ValueError("Invalid archive index task binding")
    return result


def decode(text):
    if not isinstance(text, str):
        raise ValueError("Archive index checker response must be JSON")
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    result = json.loads(fenced.group(1) if fenced else text)
    if not isinstance(result, dict):
        raise ValueError("Archive index checker response must be an object")
    return result


def inventory_paths(inventory, contract, value, *, deadline=None):
    """Validate immutable baseline and preview artifacts before handing them to a checker."""
    root = Path(contract).parent / "archive"
    workflow.require(isinstance(inventory, dict) and isinstance(inventory.get("documents"), list),
                     "Invalid archive index inventory")
    paths = {}
    for row in inventory["documents"]:
        workflow.require(isinstance(row, dict) and isinstance(row.get("before_sha256"), str)
                         and re.fullmatch(r"[0-9a-f]{64}", row["before_sha256"])
                         and row.get("baseline_sha256") == row["before_sha256"]
                         and isinstance(row.get("baseline_path"), str), "Invalid archive index baseline")
        baseline = Path(row["baseline_path"])
        workflow.require(baseline == root / "index-baselines" / (row["before_sha256"] + ".bin"),
                         "Archive index baseline must be run-local")
        artifacts = [(baseline, row["before_sha256"])]
        if "preview_path" in row:
            workflow.require(isinstance(row["preview_path"], str) and isinstance(row.get("preview_sha256"), str)
                             and re.fullmatch(r"[0-9a-f]{64}", row["preview_sha256"]), "Invalid archive index preview")
            preview = Path(row["preview_path"])
            workflow.require(preview.parent == root / "index-previews" and re.fullmatch(r"[0-9a-f]{64}\.md", preview.name),
                             "Archive index preview must be run-local")
            artifacts.append((preview, row["preview_sha256"]))
        for path, digest in artifacts:
            workflow.guard_path(path, value)
            workflow.require(index_files.pinned_sha(path, state=workflow.state, deadline=deadline) == digest,
                             "Archive index snapshot changed")
            workflow.require(str(path) not in paths or paths[str(path)] == digest, "Conflicting archive index snapshot")
            paths[str(path)] = digest
    return paths


def reject_later_attempts(contract, value, base, number):
    """Never reconstruct an earlier boundary after a later attempt exists."""
    for directory in (Path(contract).parent / "operations", Path(contract).parent / "telemetry"):
        runtime.guard(contract, [directory])
        if not workflow.guarded_exists(directory, value):
            continue
        for name in workflow.guarded_names(directory, value):
            match = re.match(re.escape(base) + r"-retry-([1-9][0-9]*)(?:-|\.)", name)
            if match and int(match.group(1)) > number:
                raise ValueError("Archive index review history has a missing earlier attempt")


def active_operation(contract, value, certificate_hash):
    """Observe an in-flight checker without repeatedly rescanning large indexes."""
    contract = Path(contract)
    operations = contract.parent / "operations"
    base = "auto-index-review-" + certificate_hash
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    runtime.guard(contract, [operations])
    for number in range(limit + 1):
        identifier = base + ("-retry-" + str(number) if number else "")
        end = contract.parent / "telemetry" / (identifier + "-end.json")
        task = operations / (identifier + "-task.json")
        runtime.guard(contract, [end, task])
        if phase.artifact_exists(end):
            continue
        reject_later_attempts(contract, value, base, number)
        if phase.artifact_exists(task):
            observed = phase.agent_operation.inspect(operations, identifier)
            if observed.get("status") in {"running", "uncertain"}:
                return {"status": ("blocked" if observed.get("binding_status") == "unverified" and observed["status"] == "uncertain" else observed["status"]), "stage": "archive-index-review", "phase_id": identifier,
                        **({"reason": observed["binding_reason"], "observation": observed}
                           if observed.get("binding_status") == "unverified" else {})}
        return None
    return None


def advance(project, contract, value, certificate_hash, preparation_path, inventory_path, host, executable,
            *, refresh, verify_ready, verify_models=True):
    """Return a source-bound selection or reconcile one bounded checker attempt."""
    project, contract, preparation_path, inventory_path = map(Path, (project, contract, preparation_path, inventory_path))
    if (not project.is_absolute() or not contract.is_absolute() or not preparation_path.is_absolute()
            or inventory_path.parent != contract.parent / "archive" or not inventory_path.name.startswith("indexes-")):
        raise ValueError("Invalid archive index review inputs")
    runtime.guard(contract, [project, Path(executable), preparation_path, inventory_path])
    deadline = journal.autonomous_deadline(str(contract))
    inventory_bytes = workflow.state.capture_bytes(inventory_path)
    inventory = json.loads(inventory_bytes)
    inventory_hash = index_files.pinned_sha(inventory_path, state=workflow.state, deadline=deadline)
    workflow.require(hashlib.sha256(inventory_bytes).hexdigest() == inventory_hash
                     and inventory_path.name == "indexes-" + workflow.state.digest(inventory) + ".json",
                     "Archive index inventory name does not bind its content")
    expected = context_for(contract, value, certificate_hash, preparation_path, inventory_path, inventory_hash)
    preparation_bytes = workflow.state.capture_bytes(preparation_path)
    prepared = json.loads(preparation_bytes)
    workflow.require(isinstance(prepared, dict) and inventory.get("run_id") == value["run_id"]
                     and hashlib.sha256(preparation_bytes).hexdigest() == expected["PREPARATION_SHA256"]
                     and inventory.get("preparation_path") == str(preparation_path)
                     and inventory.get("preparation_sha256") == expected["PREPARATION_SHA256"]
                     and prepared.get("contract_path") == str(contract)
                     and prepared.get("certificate_sha256") == certificate_hash
                     and prepared.get("source_sha256") == value["plan_sha256"]
                     and all(isinstance(prepared.get(key), str) for key in (
                         "coverage_path", "coverage_sha256", "preview_path", "preview_sha256")),
                     "Archive index inputs differ from preparation")
    workflow.require(Path(prepared["coverage_path"]).parent == contract.parent / "archive"
                     and Path(prepared["preview_path"]).parent == contract.parent / "archive",
                     "Archive review inputs must be run-local")
    required = {prepared["coverage_path"]: prepared["coverage_sha256"],
                prepared["preview_path"]: prepared["preview_sha256"],
                value["approved_snapshot"]: value["plan_sha256"]}
    for path, digest in required.items():
        workflow.guard_path(path, value)
        workflow.require(index_files.pinned_sha(path, state=workflow.state, deadline=deadline) == digest,
                         "Archive review input changed")
    snapshots = inventory_paths(inventory, contract, value, deadline=deadline)
    expected_artifacts = {str(contract): index_files.pinned_sha(contract, state=workflow.state, deadline=deadline),
                          str(contract.parent / "completion.json"): certificate_hash,
                          str(preparation_path): expected["PREPARATION_SHA256"], str(inventory_path): inventory_hash,
                          **required, **snapshots}
    base = "auto-index-review-" + certificate_hash
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    operations = contract.parent / "operations"
    runtime.guard(contract, [operations])
    existing_attempts = (workflow.guarded_exists(operations, value) and any(
        name.startswith(base + "-") for name in workflow.guarded_names(operations, value)))
    if inventory.get("documents") == [] and not existing_attempts:
        report = {"schema_version": 1, "inventory_sha256": inventory_hash, "whole_inventory_inspected": True, "documents": []}
        result = selection.validate(report, inventory, inventory_hash)
        if refresh().get("indexes_path") != str(inventory_path):
            return {"status": "running", "stage": "archive-index-review", "reason": "Archive inventory changed; reconciling"}
        verify_ready()
        record = {"schema_version": 1, "run_id": value["run_id"], "phase_id": None, "report": report,
                  "result": result, "technical_retries_used": 0, "technical_retries_limit": limit,
                  "artifact_hashes": dict(sorted(expected_artifacts.items()))}
        output = contract.parent / "archive" / ("auto-index-review-empty-" + workflow.state.digest(record) + ".json")
        runtime.guard(contract, [output])
        for path, digest in expected_artifacts.items():
            workflow.guard_path(path, value)
            workflow.require(record["artifact_hashes"].get(path) == digest
                             and index_files.pinned_sha(path, state=workflow.state, deadline=deadline) == digest,
                             "Archive index evidence changed during publication")
        verify_ready()
        review.review.publish_once(output, record)
        return {"status": "blocked", "stage": "archive", "reason": "Archive prepared; publication is pending",
                "selection_path": str(output), "index_update_paths": [], "unresolved_indexes": [],
                "technical_retries_used": 0, "technical_retries_limit": limit}
    for number in range(limit + 1):
        identifier = base + ("-retry-" + str(number) if number else "")
        declaration_path = operations / (identifier + "-dispatch.json")
        task_path = operations / (identifier + "-task.json")
        start_path = contract.parent / "telemetry" / (identifier + "-start.json")
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        runtime.guard(contract, [operations, declaration_path, task_path, start_path, end_path])
        prompt = prompt_for(expected, contract, identifier)
        bound = expected
        if phase.artifact_exists(declaration_path):
            declaration, _ = journal.read(declaration_path)
            prompt = declaration.get("prompt") if isinstance(declaration, dict) else None
            bound = recorded_context(prompt)
            fixed = {key: value for key, value in expected.items() if key not in {
                "INVENTORY_PATH", "INVENTORY_SHA256", "PREPARATION_PATH", "PREPARATION_SHA256"}}
            if (any(bound.get(key) != value for key, value in fixed.items()) or set(bound) != set(expected)
                    or not isinstance(bound.get("INVENTORY_PATH"), str)
                    or Path(bound["INVENTORY_PATH"]).parent != contract.parent / "archive"
                    or not Path(bound["INVENTORY_PATH"]).name.startswith("indexes-")
                    or not isinstance(bound.get("PREPARATION_PATH"), str)
                    or Path(bound["PREPARATION_PATH"]).parent != contract.parent / "archive"
                    or not (Path(bound["PREPARATION_PATH"]).name == "preparation.json"
                            or re.fullmatch(r"preparation-[0-9a-f]{64}\.json", Path(bound["PREPARATION_PATH"]).name))
                    or index_files.pinned_sha(bound["INVENTORY_PATH"], state=workflow.state, deadline=deadline) != bound.get("INVENTORY_SHA256")
                    or index_files.pinned_sha(bound["PREPARATION_PATH"], state=workflow.state, deadline=deadline) != bound.get("PREPARATION_SHA256")):
                raise ValueError("Recorded index review differs from its fixed inputs")
            prior_preparation = json.loads(workflow.state.capture_bytes(Path(bound["PREPARATION_PATH"])))
            prior_inventory = json.loads(workflow.state.capture_bytes(Path(bound["INVENTORY_PATH"])))
            if (not isinstance(prior_preparation, dict) or prior_preparation.get("contract_path") != str(contract)
                    or prior_preparation.get("certificate_sha256") != certificate_hash
                    or prior_preparation.get("source_sha256") != value.get("plan_sha256")
                    or not isinstance(prior_inventory, dict)
                    or prior_inventory.get("preparation_path") != bound["PREPARATION_PATH"]
                    or prior_inventory.get("preparation_sha256") != bound["PREPARATION_SHA256"]
                    or Path(bound["INVENTORY_PATH"]).name != "indexes-" + workflow.state.digest(prior_inventory) + ".json"):
                raise ValueError("Recorded index review inventory differs from its preparation")
            prior_snapshots = inventory_paths(prior_inventory, contract, value, deadline=deadline)
            for path, digest in {bound["PREPARATION_PATH"]: bound["PREPARATION_SHA256"],
                                 bound["INVENTORY_PATH"]: bound["INVENTORY_SHA256"], **prior_snapshots}.items():
                workflow.require(path not in expected_artifacts or expected_artifacts[path] == digest,
                                 "Conflicting archive index evidence")
                expected_artifacts[path] = digest
        if not phase.artifact_exists(end_path):
            reject_later_attempts(contract, value, base, number)
            if not phase.artifact_exists(task_path):
                if verify_models:
                    review.ensure_models(project, contract, host)
                worker = phase.start(project, contract, identifier, "checker", None, host, executable, prompt)
                return {"status": "running", "stage": "archive-index-review", "phase_id": identifier,
                        "worker_pid": worker["worker_pid"]}
            observed = phase.agent_operation.inspect(operations, identifier)
            if observed["status"] in {"running", "uncertain"}:
                return {"status": observed["status"], "stage": "archive-index-review", "phase_id": identifier}
            if observed["status"] == "absent":
                if verify_models:
                    review.ensure_models(project, contract, host)
                worker = phase.start(project, contract, identifier, "checker", None, host, executable, prompt)
                return {"status": "running", "stage": "archive-index-review", "phase_id": identifier,
                        "worker_pid": worker["worker_pid"]}
            try:
                phase.agent_operation.require_phase_status(observed, "passed")
                outcome = "passed"
            except ValueError:
                outcome = "blocked" if observed["status"] in {"result", "recovered-result", "incomplete-result"} else "failed"
            closed = phase.finish(project, contract, identifier, status=outcome)
            if closed.get("status") != "recorded":
                return {"status": closed["status"], "stage": "archive-index-review", "phase_id": identifier}
        boundary, _ = journal.read(end_path)
        closed = phase.finish(project, contract, identifier, status=boundary["status"])
        if closed.get("status") != "recorded":
            return {"status": closed["status"], "stage": "archive-index-review", "phase_id": identifier}
        paths = workflow.agent_operation_seals(str(contract), value, boundary)
        if not paths:
            raise ValueError("Archive index review lacks operation evidence")
        operation_seals = boundary.get("agent_operation_artifact_hashes", {})
        for path in (str(start_path), str(end_path), *paths):
            digest = operation_seals.get(path) or index_files.pinned_sha(path, state=workflow.state, deadline=deadline)
            workflow.require(path not in expected_artifacts or expected_artifacts[path] == digest,
                             "Conflicting archive index operation evidence")
            expected_artifacts[path] = digest
        observed = closed.get("observation", {})
        actual = observed.get("agent")
        if observed.get("status") in {"result", "recovered-result"} and isinstance(actual, dict):
            try:
                report = decode(actual.get("result"))
            except (ValueError, TypeError):
                report = None
            if (bound == expected and isinstance(report, dict) and isinstance(report.get("status"), str)
                    and report["status"] in {"blocked", "interrupted", "failed"}
                    and isinstance(report.get("reason"), str) and report["reason"].strip()):
                return {"status": "blocked", "stage": "archive-index-review", "phase_id": identifier,
                        "reason": report["reason"]}
            if boundary.get("status") == "passed" and isinstance(report, dict):
                task = phase.agent_operation.load_task(operations, identifier, check_live_role=False)
                if (task.get("prompt") != prompt or task.get("role") != "plan-checker" or task.get("session_id") is not None
                        or actual.get("status") != "completed" or actual.get("session_id") != boundary.get("agent_id")):
                    raise ValueError("Archive index checker operation differs from its task")
                workflow.require_independent_checker(value, actual["session_id"])
                if bound == expected:
                    try:
                        result = selection.validate(report, inventory, inventory_hash)
                    except ValueError:
                        result = None
                    if result is not None:
                        current = refresh()
                        if current.get("indexes_path") != str(inventory_path):
                            return {"status": "running", "stage": "archive-index-review", "phase_id": identifier,
                                    "reason": "Archive inventory changed; reconciling"}
                        verify_ready()
                        record = {"schema_version": 1, "run_id": value["run_id"], "phase_id": identifier,
                                  "report": report, "result": result, "technical_retries_used": number,
                                  "technical_retries_limit": limit,
                                  "artifact_hashes": dict(sorted(expected_artifacts.items()))}
                        output = contract.parent / "archive" / (identifier + "-" + workflow.state.digest(record) + ".json")
                        runtime.guard(contract, [output])
                        for path, digest in expected_artifacts.items():
                            workflow.guard_path(path, value)
                            workflow.require(record["artifact_hashes"].get(path) == digest
                                             and index_files.pinned_sha(path, state=workflow.state, deadline=deadline) == digest,
                                             "Archive index evidence changed during publication")
                        verify_ready()
                        review.review.publish_once(output, record)
                        return {"status": "blocked", "stage": "archive", "phase_id": identifier,
                                "reason": ("Archive index references need resolution" if result["status"] == "unresolved"
                                           else "Archive prepared; publication is pending"),
                                "selection_path": str(output), "index_update_paths": result["update_paths"],
                                "unresolved_indexes": result["unresolved_paths"],
                                "technical_retries_used": number, "technical_retries_limit": limit}
        if number == limit:
            return {"status": "blocked", "stage": "archive-index-review", "phase_id": identifier,
                    "reason": "Archive index review attempts exhausted", "technical_retries_used": number,
                    "technical_retries_limit": limit}
    raise ValueError("Archive index review retry selection failed")
