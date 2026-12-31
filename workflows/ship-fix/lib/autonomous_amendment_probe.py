"""Select empirical amendment checks through a source-bound checker operation."""

import importlib.util
import json
from pathlib import Path
import re
import shlex


def load(name):
    spec = importlib.util.spec_from_file_location("ship_amendment_probe_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


review = load("autonomous_review")
agent_assessment = load("agent_assessment")
workflow, phase, journal = review.workflow, review.phase, review.journal
runtime = phase.agent_operation.runtime_access


def criteria(value, repo):
    """List required empirical additions that this repository must assess."""
    return sorted((entry for registration in value.get("_fix_amendments", [])
                   for entry in registration["criteria"] if entry.get("kind") == "empirical"
                   and entry.get("mandatory") is True and repo in entry.get("repos", [])
                   and entry.get("assessment_repo", repo) == repo), key=lambda entry: entry["id"])


def decode(text, expected):
    """Accept only one explicit argv per approved criterion; never synthesize shell text."""
    if not isinstance(text, str):
        raise ValueError("Requirement check proposal must be text")
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, flags=re.DOTALL | re.IGNORECASE)
    try:
        result = json.loads(fenced.group(1) if fenced else text)
    except (ValueError, TypeError) as error:
        raise ValueError("Requirement check proposal must be JSON") from error
    if not isinstance(result, dict):
        raise ValueError("Invalid requirement check proposal")
    if set(result) == {"status", "reason"} and result["status"] == "blocked":
        if isinstance(result["reason"], str) and result["reason"].strip():
            return result
        raise ValueError("Requirement check blocker requires a reason")
    if set(result) != {"checks"} or not isinstance(result["checks"], list):
        raise ValueError("Requirement check proposal requires checks")
    entries = {}
    for item in result["checks"]:
        if (not isinstance(item, dict) or set(item) != {"criterion_id", "argv", "reason"}
                or item.get("criterion_id") not in expected or item["criterion_id"] in entries
                or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                or not isinstance(item.get("argv"), list) or not item["argv"] or len(item["argv"]) > 256
                or any(not isinstance(arg, str) or not arg or "\0" in arg or len(arg) > 32768 for arg in item["argv"])):
            raise ValueError("Invalid requirement check entry")
        entries[item["criterion_id"]] = item
    if set(entries) != set(expected):
        raise ValueError("Requirement check proposal does not cover approved criteria")
    return {"checks": [entries[key] for key in sorted(entries)]}


def validate_commands(result, required):
    """Honor any exact command already specified by an approved requirement."""
    if result.get("status") == "blocked":
        return result
    by_id = {entry["id"]: entry for entry in required}
    for item in result["checks"]:
        criterion = by_id[item["criterion_id"]]
        if (criterion.get("command") or criterion.get("argv")) and (
                shlex.join(item["argv"]) != workflow.check_command(criterion)):
            raise ValueError("Requirement check differs from its approved command")
    return result


def prompt(project, contract, value, repo, previous, amendments, required, identifier):
    context = {"CONTRACT_PATH": str(contract), "REPO": repo, "REPO_PATH": value["repo_paths"][repo],
               "SOURCE_MANIFEST": previous["source_manifest"], "SCOPE_FILES": previous["scope_path"],
               "MATRIX_PATH": previous["matrix_path"], "EFFECTIVE_FIX_AMENDMENTS": amendments,
               "REQUIREMENTS": required, "READ_EXCLUDES": workflow.repo_read_excludes(value, repo),
               "RUN_DIR": str(contract.parent)}
    return ("RESULT_MODE=return\nIndependently inspect the approved empirical requirements and source. "
            "For each requirement propose one executable argv array for a targeted, noninteractive check. "
            "The command runs in the repository root; it must not change source or user files. "
            "Choose checks that exercise the stated scenario and produce useful output. "
            "Do not run commands or edit files. Return exactly JSON {checks:[{criterion_id,argv,reason}]}; "
            "argv is an array of nonempty strings, never a shell command string. If a necessary check cannot "
            "be proposed without external input, return {status:\"blocked\",reason:\"...\"}.\n"
            "Inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n"
            "SHIP_USAGE=" + json.dumps({"run_dir": str(contract.parent), "phase_id": identifier},
                                        ensure_ascii=True, separators=(",", ":")) + "\n")


def select_attempt(project, contract, value, repo, previous, state_hash, required):
    """Retry observed technical failures without changing the source anchor."""
    limit = value.get("autonomy", {}).get("technical_retries", 0)
    base = "auto-amendment-probe-" + state_hash
    operations = contract.parent / "operations"
    for number in range(limit + 1):
        identifier = base if number == 0 else base + "-retry-" + str(number)
        end_path = contract.parent / "telemetry" / (identifier + "-end.json")
        preintent_retry = load("agent_preintent_retry")
        marker, *_ = preintent_retry.paths(contract, identifier)
        runtime.guard(contract, [end_path, marker])
        if phase.artifact_exists(marker):
            try:
                preintent_retry.validate(contract, value, repo, identifier, state_hash, workflow=workflow,
                                         journal=journal, agent=phase.agent_operation)
            except BlockingIOError:
                return identifier, number, {"status": "running", "phase_id": identifier}
            if number == limit:
                return identifier, number, {"status": "blocked", "phase_id": identifier,
                    "reason": "Requirement proposal technical retries exhausted",
                    "technical_retries_used": number, "technical_retries_limit": limit}
            scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
            workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
            continue
        if not phase.artifact_exists(end_path):
            return identifier, number, None
        end, _ = journal.read(end_path)
        if end.get("status") not in {"passed", "failed", "blocked", "interrupted"}:
            raise ValueError("Invalid requirement proposal phase status")
        recorded = phase.finish(project, contract, identifier, status=end["status"])
        if recorded.get("status") != "recorded":
            return identifier, number, {"status": "uncertain", "phase_id": identifier}
        observed = recorded["observation"]
        actual = observed.get("agent")
        if observed.get("status") in {"result", "recovered-result"} and isinstance(actual, dict):
            try:
                reply = decode(actual.get("result"), {entry["id"] for entry in required})
                if reply.get("status") == "blocked":
                    return identifier, number, {**reply, "phase_id": identifier,
                                                "technical_retries_used": number}
            except (ValueError, TypeError, KeyError):
                pass
        technical = end["status"] != "passed" or observed.get("status") not in {"result", "recovered-result"}
        if not technical:
            try:
                if not isinstance(actual, dict) or actual.get("status") == "failed":
                    technical = True
                else:
                    validate_commands(decode(actual.get("result"), {entry["id"] for entry in required}), required)
            except (ValueError, TypeError, KeyError):
                technical = True
        if not technical:
            return identifier, number, None
        if number == limit:
            return identifier, number, {"status": "blocked", "phase_id": identifier,
                "reason": "Requirement proposal technical retries exhausted",
                "technical_retries_used": number, "technical_retries_limit": limit}
        scope = sorted(set(previous.get("scope", [])) | set(previous.get("source_scope", [])))
        workflow.fresh(value, repo, previous["source_manifest"], scope, previous.get("excludes", []))
    raise ValueError("Requirement proposal retry selection failed")


def advance(project_root, contract_path, repo, host, executable, *, verify_models=True, observe_only=False):
    """Start or resume the checker and return its actual bound command proposals."""
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Requirement check proposal requires absolute paths")
    value = workflow.contract(str(contract))
    if repo not in value["repos"] or value.get("autonomy") is None:
        raise ValueError("Requirement check proposal requires autonomous repository")
    events = workflow.history(contract.parent / repo, value)
    if not events or events[-1][2].get("status") != "gates-passed":
        raise ValueError("Requirement check proposal requires gates-passed")
    workflow.validate_history(str(contract), repo)
    state_path, previous = events[-1][1:]
    required = criteria(value, repo)
    if not required:
        return {"status": "ready", "checks": []}
    amendments = load("agent_assessment_amendments").effective(value, repo, workflow=workflow)
    identifier, attempt, stopped = select_attempt(project, contract, value, repo, previous,
                                                   workflow.guarded_sha(state_path, value), required)
    if stopped is not None:
        return stopped
    operations = contract.parent / "operations"
    declaration = operations / (identifier + "-dispatch.json")
    task = operations / (identifier + "-task.json")
    end = contract.parent / "telemetry" / (identifier + "-end.json")
    runtime.guard(contract, [project, Path(executable), operations, declaration, task, end])
    fields = {"review_source_policy": "bound", "checker_evidence_paths":
              load("agent_assessment_amendments").evidence_candidates(
                  value, previous, workflow=workflow, contract=contract, repo=repo, state_path=state_path)}
    task_prompt = prompt(project, contract, value, repo, previous, amendments, required, identifier)
    if phase.artifact_exists(declaration):
        recorded, _ = journal.read(declaration)
        expected = agent_assessment.response.bound_prompt_prefix(value, repo, state_path, previous) + task_prompt
        if recorded.get("prompt") != expected:
            raise ValueError("Recorded requirement check proposal differs from its inputs")
    if observe_only and not phase.artifact_exists(end):
        return {"status": "uncertain", "phase_id": identifier, "reason": "Proposal phase is not complete"}
    if not phase.artifact_exists(end):
        if not phase.artifact_exists(task):
            if observe_only:
                return {"status": "uncertain", "phase_id": identifier, "reason": "Proposal has not been dispatched"}
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "checker", repo, host, executable,
                                     task_prompt, phase_fields=fields)
            except ValueError:
                marker, *_ = load("agent_preintent_retry").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        observation = phase.agent_operation.inspect(operations, identifier)
        if observation["status"] == "absent":
            if observe_only:
                return {"status": "uncertain", "phase_id": identifier, "reason": "Proposal operation is not recorded"}
            diagnostic = operations / (identifier + "-worker-stderr")
            runtime.guard(contract, [diagnostic])
            if phase.artifact_exists(diagnostic):
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    load("agent_preintent_retry").record(contract, value, repo, identifier,
                        workflow.guarded_sha(state_path, value), workflow=workflow, journal=journal,
                        agent=phase.agent_operation)
                    return {"status": "running", "phase_id": identifier}
            if verify_models:
                review.ensure_models(project, contract, host)
            try:
                worker = phase.start(project, contract, identifier, "checker", repo, host, executable,
                                     task_prompt, phase_fields=fields)
            except ValueError:
                marker, *_ = load("agent_preintent_retry").paths(contract, identifier)
                if phase.artifact_exists(marker):
                    return {"status": "running", "phase_id": identifier}
                raise
            return {"status": "running", "phase_id": identifier, "worker_pid": worker["worker_pid"]}
        if observation["status"] in {"running", "uncertain"}:
            return {"status": ("blocked" if observation.get("binding_status") == "unverified"
                               and observation["status"] == "uncertain" else observation["status"]),
                    "phase_id": identifier,
                    **({"reason": observation["binding_reason"], "observation": observation}
                       if observation.get("binding_status") == "unverified" else {})}
        try:
            phase.agent_operation.require_phase_status(observation, "passed")
            outcome = "passed"
        except ValueError:
            outcome = "failed"
        result = phase.finish(project, contract, identifier, status=outcome)
        if result["status"] != "recorded":
            return {"status": result["status"], "phase_id": identifier}
    boundary, _ = journal.read(end)
    observed = phase.agent_operation.inspect(operations, identifier, recorded_end=boundary)
    if boundary.get("status") != "passed":
        return advance(project, contract, repo, host, executable, verify_models=verify_models, observe_only=observe_only)
    phase.agent_operation.require_phase_status(observed, "passed")
    try:
        result = validate_commands(decode(observed["agent"]["result"], {entry["id"] for entry in required}), required)
    except (ValueError, KeyError, TypeError):
        return advance(project, contract, repo, host, executable, verify_models=verify_models, observe_only=observe_only)
    if result.get("status") == "blocked":
        return {**result, "phase_id": identifier}
    return {"status": "ready", "phase_id": identifier, "checks": result["checks"],
            "technical_retries_used": attempt}
