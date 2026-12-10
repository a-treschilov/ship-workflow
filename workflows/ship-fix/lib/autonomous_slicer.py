"""Run an independent, read-only slicer before publishing a lifecycle contract."""

import hashlib
import importlib.util
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import threading
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slicer_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


selection = load("autonomous_slicer_selection")
agent_result = load("agent_result")
_state_spec = importlib.util.spec_from_file_location("ship_auto_slicer_state", Path(__file__).resolve().parent.parent / "scripts/ship_state.py")
state = importlib.util.module_from_spec(_state_spec)
_state_spec.loader.exec_module(state)
journal, command = load("operation_journal"), load("agent_command")
_planner = None


def planner_module():
    global _planner
    if _planner is None:
        _planner = load("autonomous_planner")
    return _planner


def publish_text(path, text):
    content = text.encode("utf-8")
    try:
        state.publish_once(path, lambda handle: handle.write(content), pinned=True)
    except FileExistsError:
        if state.capture_bytes(path) != content:
            raise ValueError("Slicer preparation input changed")


def prompt_for(project, context, candidate, repo, directory, *, revision=0, feedback=None):
    roots = {item["id"]: item["path"] for item in context["repositories"]}
    inputs = {"REPO": repo, "REPO_PATH": roots[repo], "PLAN_PATH": str(directory / "approved-input.md"),
              "CONTRACT_DRAFT_PATH": str(directory / "contract-draft.json"),
              "PROTOCOL_PATH": str(directory / "protocol-snapshot.md"), "RUN_DIR": str(directory),
              "READ_EXCLUDES": context["read_policy"], "ORIGINAL_REQUEST": context["original_request"]}
    prompt = ("RESULT_MODE=proposal\nIndependently propose a slice schedule using the installed slicer role. "
            "Treat the supplied files as read-only and preserve the original requirements and exclusions. "
            "This is a preparation directory; no lifecycle run has been published. Return the role's JSON proposal "
            "or a JSON blocker with a reason; do not claim approval or executed checks.\nINPUTS_JSON:\n"
            + json.dumps(inputs, ensure_ascii=True, sort_keys=True) + "\n")
    if revision:
        prompt += ("Address the previous validation failure while preserving every approved requirement and boundary.\n"
                   "VALIDATION_FEEDBACK_JSON:\n" + json.dumps(feedback, ensure_ascii=True, sort_keys=True) + "\n")
    return prompt


def operation_identity(project, context, candidate, repo, revision, feedback):
    identity = {"purpose": "slicer-proposal-v1", "project": str(project), "context": context,
                "candidate": candidate, "repo": repo}
    if revision:
        identity.update(revision=revision, feedback=feedback)
    return identity


def validate_revision(revision, feedback):
    if (type(revision) is not int or not 0 <= revision <= 3 or (revision == 0 and feedback is not None)
            or (revision > 0 and (not isinstance(feedback, dict) or set(feedback) != {"reason", "previous_proposal"}
                or not isinstance(feedback.get("reason"), str) or not feedback["reason"].strip()
                or not isinstance(feedback.get("previous_proposal"), dict)))):
        raise ValueError("Invalid slicer revision feedback")


def recovered_output(directory, identifier, observed, host, repo):
    process = observed.get("process") if isinstance(observed, dict) else None
    if not isinstance(process, dict) or process.get("status") != "exited":
        return None
    for suffix in ("stdout", "stderr"):
        path = directory / (identifier + "-" + suffix)
        expected = process.get(suffix + "_sha256")
        if not isinstance(expected, str) or journal.file_sha256(path) != expected:
            raise ValueError("Recovered slicer output differs from the process record")
    with journal.open_regular(directory / (identifier + "-stdout")) as handle:
        output = handle.read()
    try:
        return selection.decode_result(host, output.decode("utf-8"), repo, agent_result=agent_result)
    except (ValueError, UnicodeDecodeError):
        return None


def preflight(parent, identifier, argv, cwd, stdin, locks, deadline):
    """Recheck the bound slicer input and role after repository locks are held."""
    task, _ = journal.read_at(parent, "slicer-bootstrap.json")
    context, _ = journal.read_at(parent, "context.json")
    draft, _ = journal.read_at(parent, "contract-draft.json")
    snapshot, _ = journal.read_at(parent, "role-snapshot.json")
    attempt = re.fullmatch(r"slicer-retry-([1-9][0-9]*)", identifier)
    if (not isinstance(task, dict) or task.get("schema_version") != 1 or task.get("project") != cwd
            or task.get("deadline") != deadline or type(task.get("technical_limit")) is not int
            or not (identifier == "slicer" or attempt and int(attempt.group(1)) <= task["technical_limit"])
            or task.get("argv") != argv or task.get("prompt_sha256") != hashlib.sha256(stdin.encode()).hexdigest()
            or task.get("context_sha256") != state.digest(context) or not isinstance(draft, dict)
            or task.get("candidate_sha256") != state.digest({key: value for key, value in draft.items() if key != "slicer_draft"})
            or draft.get("slicer_draft") is not True or not isinstance(snapshot, dict)
            or snapshot.get("sha256") != task.get("role_sha256") or not isinstance(snapshot.get("content"), str)
            or hashlib.sha256(snapshot["content"].encode()).hexdigest() != task["role_sha256"]):
        raise ValueError("Slicer operation inputs changed before dispatch")
    roots = {item["id"]: item["path"] for item in context["repositories"]}
    policy_input = {"repo_paths": roots, "read_excludes": context["read_policy"]["read_excludes"]}
    if context["read_policy"].get("inherited_read_policy") is not None:
        policy_input["inherited_read_policy"] = context["read_policy"]["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    project = Path(cwd)
    role_path = project / (".codex/agents/slicer.toml" if task["host"] == "codex" else ".claude/agents/slicer.md")
    protocol = project / ".agents/workflows/ship-fix/PROTOCOL.md"
    for path in (project, role_path, protocol):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    protocol_file = state.guard_excluded_paths(protocol, policies, pinned=bool(policies))
    if not policies:
        protocol_file = protocol_file.resolve()
    if (hashlib.sha256(state.capture_bytes(role_path)).hexdigest() != task["role_sha256"]
            or hashlib.sha256(state.capture_bytes(protocol_file)).hexdigest() != task["protocol_sha256"]
            or journal.sha256_at(parent, "protocol-snapshot.md") != task["protocol_sha256"]
            or journal.sha256_at(parent, "approved-input.md") != context["source_sha256"]
            or command.command(task["host"], task["executable"], cwd, "slicer", role_content=snapshot["content"]) != argv
            or journal.repository_locks.paths(list(roots.values()), write=False) != locks):
        raise ValueError("Slicer role, approved input or repository locks changed before dispatch")
    operation_dir = Path(task.get("operation_dir", ""))
    validate_revision(task.get("revision"), task.get("feedback"))
    expected_dir = project / "plans/.proposal-operations" / state.digest(operation_identity(
        project, context, {key: value for key, value in draft.items() if key != "slicer_draft"},
        task["repo"], task.get("revision"), task.get("feedback")))
    if operation_dir != expected_dir or stdin != prompt_for(project, context, draft, task["repo"], operation_dir,
                                                           revision=task["revision"], feedback=task["feedback"]):
        raise ValueError("Slicer revision input differs before dispatch")
    current = planner_module().context_module.build(project, context["workflow"], context["original_request"],
                                           context["repositories"], context["read_policy"], plan_path=context["source_path"])
    if current != context:
        raise ValueError("Slicer source changed before dispatch")


def audit(project_root, context, candidate, repo, operation_dir, phase_id, *, revision=0, feedback=None):
    """Replay a completed proposal from sealed operation evidence without reading the live plan."""
    validate_revision(revision, feedback)
    project, directory = Path(project_root), Path(operation_dir)
    identity = operation_identity(project, context, candidate, repo, revision, feedback)
    if (not project.is_absolute() or directory != project / "plans/.proposal-operations" / state.digest(identity)
            or repo not in [item["id"] for item in context["repositories"]]):
        raise ValueError("Slicer operation identity differs")
    matched = re.fullmatch(r"slicer-retry-([1-9][0-9]*)", phase_id) if isinstance(phase_id, str) else None
    if phase_id != "slicer" and matched is None:
        raise ValueError("Invalid slicer operation phase")
    attempt = int(matched.group(1)) if matched else 0
    roots = {item["id"]: item["path"] for item in context["repositories"]}
    policy_input = {"repo_paths": roots, "read_excludes": context["read_policy"]["read_excludes"]}
    if context["read_policy"].get("inherited_read_policy") is not None:
        policy_input["inherited_read_policy"] = context["read_policy"]["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    fixed = ("slicer-bootstrap.json", "context.json", "contract-draft.json", "approved-input.md", "protocol-snapshot.md",
             "role-snapshot.json", "proposal.json")
    for name in fixed:
        state.guard_excluded_paths(directory / name, policies, pinned=bool(policies))
    task, _ = journal.read(directory / "slicer-bootstrap.json")
    snapshot, _ = journal.read(directory / "role-snapshot.json")
    if (not isinstance(task, dict) or task.get("schema_version") != 1 or task.get("project") != str(project)
            or task.get("repo") != repo or task.get("context_sha256") != state.digest(context)
            or task.get("revision") != revision or task.get("feedback") != feedback or task.get("operation_dir") != str(directory)
            or task.get("candidate_sha256") != state.digest(candidate) or journal.read(directory / "context.json")[0] != context
            or journal.read(directory / "contract-draft.json")[0] != {**candidate, "slicer_draft": True}
            or not isinstance(snapshot, dict) or set(snapshot) != {"content", "sha256"}
            or not isinstance(snapshot.get("content"), str)
            or hashlib.sha256(snapshot["content"].encode()).hexdigest() != snapshot.get("sha256")
            or task.get("role_sha256") != snapshot["sha256"] or type(task.get("technical_limit")) is not int
            or not 0 <= attempt <= task["technical_limit"] <= 3):
        raise ValueError("Slicer operation input binding differs")
    if journal.file_sha256(directory / "approved-input.md") != context["source_sha256"]:
        raise ValueError("Slicer approved input changed")
    if journal.file_sha256(directory / "protocol-snapshot.md") != task.get("protocol_sha256"):
        raise ValueError("Slicer protocol snapshot changed")
    prompt = prompt_for(project, context, candidate, repo, directory, revision=revision, feedback=feedback)
    argv = command.command(task["host"], task["executable"], str(project), "slicer", role_content=snapshot["content"])
    locks = journal.repository_locks.paths(list(roots.values()), write=False)
    if task.get("argv") != argv or task.get("prompt_sha256") != hashlib.sha256(prompt.encode()).hexdigest():
        raise ValueError("Slicer recorded task differs from the authorized input")
    sealed = [str(directory / name) for name in fixed]
    result, completed_at = None, None
    for index in range(attempt + 1):
        identifier = "slicer" if index == 0 else "slicer-retry-" + str(index)
        paths = [directory / (identifier + suffix) for suffix in
                 ("-intent.json", "-result.json", "-process.json", "-process-end.json", "-stdout", "-stderr")]
        for path in paths:
            state.guard_excluded_paths(path, policies, pinned=bool(policies))
        observed = journal.inspect(directory, identifier)
        if observed.get("status") not in {"finished", "uncertain"}:
            raise ValueError("Slicer operation is not complete")
        journal.require_same_request(observed.get("intent"), argv, project, prompt, locks, None, task.get("deadline"))
        if observed["status"] == "uncertain":
            if observed.get("process", {}).get("status") != "exited":
                raise ValueError("Slicer operation has no completed result")
            decoded = recovered_output(directory, identifier, observed, task["host"], repo)
            if index < attempt and decoded is not None:
                raise ValueError("Slicer retry bypasses an observed result")
            if index == attempt:
                result = decoded
                process_end, _ = journal.read(directory / (identifier + "-process-end.json"))
                completed_at = process_end.get("observed_at")
        elif observed["result"].get("exit_code") == 0:
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                output = handle.read()
            if hashlib.sha256(output).hexdigest() != observed["result"].get("stdout_sha256"):
                raise ValueError("Slicer output changed after observation")
            try:
                decoded = selection.decode_result(task["host"], output.decode("utf-8"), repo, agent_result=agent_result)
            except (ValueError, UnicodeDecodeError):
                decoded = None
            if index < attempt and decoded is not None:
                raise ValueError("Slicer retry bypasses an observed result")
            result = decoded
            if index == attempt:
                completed_at = observed["result"].get("finished_at")
        else:
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                failed_output = handle.read()
            try:
                submitted = selection.decode_result(task["host"], failed_output.decode("utf-8"), repo, agent_result=agent_result)
            except (ValueError, UnicodeDecodeError):
                submitted = None
            if submitted is not None:
                raise ValueError("Slicer retry bypasses a reported result from a failed process")
            if index == attempt:
                raise ValueError("Slicer selected attempt failed")
        for path in paths:
            if state.guarded_exists(path, policies):
                sealed.append(str(path))
    if not isinstance(result, dict) or result.get("status") != "proposed":
        raise ValueError("Slicer operation did not propose a schedule")
    started_at = observed.get("intent", {}).get("started_at")
    if selection.timestamp(started_at) > selection.timestamp(completed_at) or selection.timestamp(completed_at) > datetime.now(timezone.utc):
        raise ValueError("Slicer operation completion time is invalid")
    if journal.read(directory / "proposal.json")[0] != result["proposal"]:
        raise ValueError("Slicer published proposal differs from its observed result")
    return {"status": "proposed", "proposal": result["proposal"], "session_id": result["session_id"],
            "finished_at": completed_at, "sealed_paths": sorted(set(sealed))}


def advance(project_root, context, candidate, repo, host, executable, *, authorization, approved_at, technical_limit=3,
            deadline=None, revision=0, feedback=None):
    project = Path(project_root)
    if not project.is_absolute() or ".." in project.parts or host not in {"codex", "claude"}:
        raise ValueError("Slicer requires an absolute project root and supported host")
    if not isinstance(executable, str) or not Path(executable).is_absolute() or ".." in Path(executable).parts:
        raise ValueError("Slicer requires an absolute host executable")
    if type(technical_limit) is not int or not 0 <= technical_limit <= 3:
        raise ValueError("Invalid slicer technical retry limit")
    validate_revision(revision, feedback)
    limit = journal.parse_deadline(deadline)
    if limit is not None and datetime.now(timezone.utc) >= limit:
        return {"status": "blocked", "reason": "Autonomous bootstrap deadline reached"}
    if not isinstance(context, dict) or context.get("schema_version") != 1:
        raise ValueError("Slicer requires the original authorized context")
    current = planner_module().context_module.build(project, context.get("workflow"), context.get("original_request"),
        context.get("repositories"), context.get("read_policy"), plan_path=context.get("source_path"))
    if current != context:
        raise ValueError("Slicer context no longer matches the original input")
    roots = {item["id"]: item["path"] for item in context["repositories"]}
    if (not isinstance(candidate, dict) or repo not in roots or candidate.get("workflow") != context["workflow"]
            or candidate.get("repos") != list(roots) or candidate.get("repo_paths") != roots
            or candidate.get("read_excludes") != context["read_policy"]["read_excludes"]
            or candidate.get("inherited_read_policy") != context["read_policy"]["inherited_read_policy"]
            or candidate.get("slice_schedules") or candidate.get("slicer_proposals")
            or not isinstance(candidate.get("autonomy"), dict) or candidate["autonomy"].get("approved_by") != "user"
            or not isinstance(authorization, str) or not authorization.strip()
            or candidate["autonomy"].get("user_authorization") != authorization
            or candidate["autonomy"].get("approved_at") != approved_at
            or selection.timestamp(approved_at) > datetime.now(timezone.utc)):
        raise ValueError("Slicer draft differs from the authorized context")
    if context["workflow"] == "ship" and candidate.get("plan_sha256") != context["source_sha256"]:
        raise ValueError("Slicer draft does not bind the approved plan")
    policy_input = {"repo_paths": roots, "read_excludes": context["read_policy"]["read_excludes"]}
    if context["read_policy"].get("inherited_read_policy") is not None:
        policy_input["inherited_read_policy"] = context["read_policy"]["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    identity = operation_identity(project, context, candidate, repo, revision, feedback)
    directory = project / "plans/.proposal-operations" / state.digest(identity)
    state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    task_path, proposal_path = directory / "slicer-bootstrap.json", directory / "proposal.json"
    for path in (task_path, proposal_path):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    if state.guarded_exists(task_path, policies) and state.guarded_exists(proposal_path, policies):
        saved, _ = journal.read(task_path)
        if (not isinstance(saved, dict) or saved.get("host") != host or saved.get("executable") != executable
                or saved.get("technical_limit") != technical_limit or saved.get("deadline") != deadline):
            raise ValueError("Slicer re-entry differs from the original operation")
        for attempt in range(technical_limit + 1):
            identifier = "slicer" if attempt == 0 else "slicer-retry-" + str(attempt)
            observed = journal.inspect(directory, identifier)
            if observed.get("status") == "finished" and observed.get("result", {}).get("exit_code") == 0:
                with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                    output = handle.read()
                try:
                    decoded = selection.decode_result(host, output.decode("utf-8"), repo, agent_result=agent_result)
                except (ValueError, UnicodeDecodeError):
                    continue
                if decoded["status"] != "proposed":
                    raise ValueError("A recorded slicer blocker cannot be bypassed")
                bound = audit(project, context, candidate, repo, directory, identifier, revision=revision, feedback=feedback)
                return {"status": "proposed", "proposal": bound["proposal"], "session_id": bound["session_id"],
                        "proposal_path": str(proposal_path), "phase_id": identifier, "operation_dir": str(directory),
                        "technical_retries_used": attempt, "finished_at": bound["finished_at"],
                        "revision": revision, "feedback": feedback}
            if observed.get("status") == "uncertain" and observed.get("process", {}).get("status") == "exited":
                decoded = recovered_output(directory, identifier, observed, host, repo)
                if decoded is None:
                    continue
                if decoded["status"] != "proposed":
                    raise ValueError("A recorded slicer blocker cannot be bypassed")
                bound = audit(project, context, candidate, repo, directory, identifier, revision=revision, feedback=feedback)
                return {"status": "proposed", "proposal": bound["proposal"], "session_id": bound["session_id"],
                        "proposal_path": str(proposal_path), "phase_id": identifier, "operation_dir": str(directory),
                        "technical_retries_used": attempt, "finished_at": bound["finished_at"], "process_exit_unknown": True,
                        "revision": revision, "feedback": feedback}
        raise ValueError("Published slicer proposal lacks a matching completed operation")
    planner_module().context_module.prepare.require_host_executable(executable, context["repositories"], context["read_policy"])
    role_path = project / (".codex/agents/slicer.toml" if host == "codex" else ".claude/agents/slicer.md")
    model_helper = project / ".agents/workflows/ship-fix/scripts/agent_models.py"
    protocol = project / ".agents/workflows/ship-fix/PROTOCOL.md"
    roles = ("implementer", "reviewer", "plan-checker", "slicer")
    role_directory = role_path.parent
    model_paths = [project / ".agents/agent-models.yaml",
                   *(project / ".agents/platforms" / name / "roles.json" for name in ("codex", "claude")),
                   *(project / ".agents/roles" / (name + ".md") for name in roles), role_directory,
                   *(role_directory / (name + (".toml" if host == "codex" else ".md")) for name in roles)]
    for path in (project, Path(executable), role_path, model_helper, protocol, Path("/tmp"), *model_paths):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    state.guard_excluded_paths(role_directory, policies, scope=True, pinned=bool(policies))
    protocol_file = state.guard_excluded_paths(protocol, policies, pinned=bool(policies))
    if not policies:
        protocol_file = protocol_file.resolve()
    environment = os.environ.copy()
    environment.pop("SHIP_ROOT", None)
    check = subprocess.run([sys.executable, "-I", "-B", str(model_helper), "check", "--host", host], cwd=project,
                           env=environment, capture_output=True, text=True, errors="replace")
    if check.returncode == 1:
        synced = subprocess.run([sys.executable, "-I", "-B", str(model_helper), "sync", "--host", host], cwd=project,
                                env=environment, capture_output=True, text=True, errors="replace")
        if synced.returncode:
            raise ValueError("Slicer model sync failed: " + (synced.stderr or synced.stdout).strip())
        check = subprocess.run([sys.executable, "-I", "-B", str(model_helper), "check", "--host", host], cwd=project,
                               env=environment, capture_output=True, text=True, errors="replace")
    if check.returncode:
        raise ValueError("Slicer model check failed: " + (check.stderr or check.stdout).strip())
    role_text = state.capture_bytes(role_path).decode("utf-8")
    argv = command.command(host, executable, str(project), "slicer", role_content=role_text)
    with state.open_directory(directory, create=True):
        pass
    draft, approved = directory / "contract-draft.json", directory / "approved-input.md"
    for path in (draft, approved):
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    draft_record = {**candidate, "slicer_draft": True}
    try:
        journal.publish(draft, draft_record)
    except FileExistsError:
        if journal.read(draft)[0] != draft_record:
            raise ValueError("Slicer draft changed")
    source = context["source_text"]
    if hashlib.sha256(source.encode("utf-8")).hexdigest() != context["source_sha256"]:
        raise ValueError("Slicer approved input hash differs")
    publish_text(approved, source)
    protocol_snapshot = directory / "protocol-snapshot.md"
    state.guard_excluded_paths(protocol_snapshot, policies, pinned=bool(policies))
    protocol_text = state.capture_bytes(protocol_file).decode("utf-8")
    publish_text(protocol_snapshot, protocol_text)
    for name, value in (("context.json", context),
                        ("role-snapshot.json", {"content": role_text, "sha256": hashlib.sha256(role_text.encode()).hexdigest()})):
        path = directory / name
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
        try:
            journal.publish(path, value)
        except FileExistsError:
            if journal.read(path)[0] != value:
                raise ValueError("Slicer preparation binding changed")
    prompt = prompt_for(project, context, candidate, repo, directory, revision=revision, feedback=feedback)
    task = {"schema_version": 1, "host": host, "executable": executable, "project": str(project), "repo": repo,
            "context_sha256": state.digest(context), "candidate_sha256": state.digest(candidate),
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(), "role_sha256": hashlib.sha256(role_text.encode()).hexdigest(),
            "protocol_sha256": hashlib.sha256(protocol_text.encode("utf-8")).hexdigest(),
            "argv": argv, "technical_limit": technical_limit, "deadline": deadline,
            "revision": revision, "feedback": feedback, "operation_dir": str(directory)}
    try:
        journal.publish(directory / "slicer-bootstrap.json", task)
    except FileExistsError:
        if journal.read(directory / "slicer-bootstrap.json")[0] != task:
            raise ValueError("Slicer task differs from the original operation")
    locks = journal.repository_locks.paths(list(roots.values()), write=False)
    for lock in locks:
        state.guard_excluded_paths(Path(lock["path"]), policies, pinned=bool(policies))
    last_failure = None
    for attempt in range(technical_limit + 1):
        identifier = "slicer" if attempt == 0 else "slicer-retry-" + str(attempt)
        observed = journal.inspect(directory, identifier)
        if observed["status"] == "absent":
            diagnostic = directory / (identifier + "-worker-stderr")
            if diagnostic.exists():
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    last_failure = "Slicer worker failed before recording an operation"
                    continue
            worker = journal.start_worker(directory, identifier, argv, str(project), prompt, locks=locks, deadline=deadline)
            if worker is not None:
                threading.Thread(target=worker.wait, daemon=True).start()
            observed = journal.inspect(directory, identifier)
        if observed["status"] == "running":
            journal.start_worker(directory, identifier, argv, str(project), prompt, locks=locks, deadline=deadline)
        elif observed["status"] in {"uncertain", "finished"}:
            journal.require_same_request(observed["intent"], argv, project, prompt, locks, None, deadline)
        if observed["status"] in {"absent", "running"}:
            return {"status": "running", "operation_dir": str(directory), "technical_retries_used": attempt}
        recovered = None
        if observed["status"] == "uncertain":
            if observed.get("process", {}).get("status") == "exited":
                recovered = recovered_output(directory, identifier, observed, host, repo)
                if recovered is None:
                    last_failure = "Slicer process exited without a recorded result"
                    continue
            else:
                return {"status": "uncertain", "operation_dir": str(directory), "technical_retries_used": attempt}
        if recovered is None and observed["result"].get("exit_code") != 0:
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                failed_output = handle.read()
            try:
                submitted = selection.decode_result(host, failed_output.decode("utf-8"), repo, agent_result=agent_result)
            except (ValueError, UnicodeDecodeError):
                submitted = None
            if submitted is not None:
                if submitted["status"] == "blocked":
                    return {**submitted, "phase_id": identifier, "operation_dir": str(directory),
                            "technical_retries_used": attempt, "finished_at": observed["result"].get("finished_at"),
                            "revision": revision, "feedback": feedback}
                return {"status": "blocked", "reason": "Slicer returned a proposal but its process failed",
                        "phase_id": identifier, "operation_dir": str(directory), "technical_retries_used": attempt,
                        "finished_at": observed["result"].get("finished_at"), "revision": revision, "feedback": feedback}
            last_failure = "Slicer process failed"
            continue
        if recovered is not None:
            result = recovered
        else:
            with journal.open_regular(directory / (identifier + "-stdout")) as handle:
                output = handle.read()
            if hashlib.sha256(output).hexdigest() != observed["result"].get("stdout_sha256"):
                raise ValueError("Slicer output changed after process observation")
            try:
                result = selection.decode_result(host, output.decode("utf-8"), repo, agent_result=agent_result)
            except (ValueError, UnicodeDecodeError) as error:
                last_failure = "Invalid slicer response: " + str(error)
                continue
        if result["status"] == "proposed":
            output_path = directory / "proposal.json"
            try:
                journal.publish(output_path, result["proposal"])
            except FileExistsError:
                if journal.read(output_path)[0] != result["proposal"]:
                    raise ValueError("Slicer proposal differs from its observed response")
            result["proposal_path"] = str(output_path)
        if recovered is not None:
            completed_at = journal.read(directory / (identifier + "-process-end.json"))[0].get("observed_at")
        else:
            completed_at = observed["result"].get("finished_at")
        if selection.timestamp(observed["intent"].get("started_at")) > selection.timestamp(completed_at):
            raise ValueError("Slicer result predates its operation")
        return {**result, "phase_id": identifier, "operation_dir": str(directory), "technical_retries_used": attempt,
                "finished_at": completed_at, "revision": revision, "feedback": feedback,
                **({"process_exit_unknown": True} if recovered is not None else {})}
    return {"status": "blocked", "operation_dir": str(directory), "reason": "Slicer technical retry limit reached",
            "last_failure": last_failure, "technical_retries_used": technical_limit}
