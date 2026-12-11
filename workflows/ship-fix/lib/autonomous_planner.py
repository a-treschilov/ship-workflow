"""Run a read-only proposal agent as an idempotent journaled operation."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from datetime import datetime, timezone


def load(name):
    spec = importlib.util.spec_from_file_location("ship_planner_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


context_module = load("autonomous_context")
command = load("agent_command")
journal = load("operation_journal")
state = context_module.state


def advance(project_root, context, host, executable, *, revision=0, feedback=None, technical_limit=3, deadline=None):
    """Start, observe or decode one proposal attempt; never publish a lifecycle run."""
    project = Path(project_root)
    if not project.is_absolute() or ".." in project.parts or host not in {"codex", "claude"}:
        raise ValueError("Planner requires an absolute project root and supported host")
    if not isinstance(executable, str) or not Path(executable).is_absolute() or ".." in Path(executable).parts:
        raise ValueError("Planner requires an absolute host executable")
    if not isinstance(context, dict) or context.get("schema_version") != 1:
        raise ValueError("Planner requires a proposal context")
    if type(revision) is not int or not 0 <= revision <= 3:
        raise ValueError("Invalid planner proposal revision")
    if type(technical_limit) is not int or not 0 <= technical_limit <= 3:
        raise ValueError("Invalid planner technical retry limit")
    limit = journal.parse_deadline(deadline)
    if limit is not None and datetime.now(timezone.utc) >= limit:
        return {"status": "blocked", "reason": "Autonomous bootstrap deadline reached"}
    if revision == 0:
        if feedback is not None:
            raise ValueError("Initial planner proposal cannot have feedback")
    elif (not isinstance(feedback, dict) or set(feedback) != {"reason", "previous_proposal"}
          or not isinstance(feedback.get("reason"), str) or not feedback["reason"].strip()
          or not isinstance(feedback.get("previous_proposal"), dict)):
        raise ValueError("Planner revision requires its prior proposal and validation reason")
    repositories = context.get("repositories")
    read_policy = context.get("read_policy")
    if not isinstance(repositories, list) or not repositories or not isinstance(read_policy, dict):
        raise ValueError("Planner context requires repositories and read policy")
    current = context_module.build(project, context.get("workflow"), context.get("original_request"),
                                   repositories, read_policy, plan_path=context.get("source_path"))
    if current != context:
        raise ValueError("Planner context no longer matches the original input")
    roots = {item["id"]: item["path"] for item in repositories}
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy.get("inherited_read_policy") is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    context_module.prepare.require_host_executable(executable, repositories, read_policy)
    roles = ("implementer", "reviewer", "plan-checker", "slicer")
    model_helper = project / ".agents/workflows/ship-fix/scripts/agent_models.py"
    role_directory = project / (".codex/agents" if host == "codex" else ".claude/agents")
    paths = [project, model_helper, project / ".agents/agent-models.yaml",
             *(project / ".agents/platforms" / name / "roles.json" for name in ("codex", "claude")),
             *(project / ".agents/roles" / (name + ".md") for name in roles), role_directory]
    paths += [role_directory / (name + (".toml" if host == "codex" else ".md")) for name in roles]
    for path in paths:
        state.guard_excluded_paths(path, policies, pinned=bool(policies))
    state.guard_excluded_paths(role_directory, policies, scope=True, pinned=bool(policies))
    environment = os.environ.copy()
    environment.pop("SHIP_ROOT", None)
    def models(action):
        return subprocess.run([sys.executable, "-I", "-B", str(model_helper), action, "--host", host],
                              cwd=project, env=environment, capture_output=True, text=True, errors="replace")
    check = models("check")
    if check.returncode == 1:
        synced = models("sync")
        if synced.returncode:
            raise ValueError("Planner model sync failed: " + (synced.stderr or synced.stdout).strip())
        check = models("check")
    if check.returncode:
        raise ValueError("Planner model check failed: " + (check.stderr or check.stdout).strip())
    role_path = role_directory / ("plan-checker.toml" if host == "codex" else "plan-checker.md")
    role_text = state.capture_bytes(role_path).decode("utf-8")
    prompt = context_module.planner_prompt(context)
    if feedback is not None:
        prompt += ("Revise the prior proposal to address the validator's reason. Preserve every original "
                   "requirement, exclusion and caller-owned boundary; do not invent evidence or reduce scope.\n"
                   "VALIDATION_FEEDBACK_JSON:\n" + json.dumps(feedback, ensure_ascii=True, sort_keys=True) + "\n")
    argv = command.command(host, executable, str(project), "plan-checker", role_content=role_text)
    task = {"schema_version": 1, "host": host, "executable": executable, "project": str(project),
            "context_sha256": state.digest(context), "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "role_sha256": hashlib.sha256(role_text.encode()).hexdigest(), "argv": argv,
            "technical_limit": technical_limit}
    if deadline is not None:
        task["deadline"] = deadline
    identity = {"project": str(project), "context": context}
    if revision:
        identity["revision"] = revision
    identifier = state.digest(identity)
    directory = project / "plans" / ".proposal-operations" / identifier
    state.guard_excluded_paths(directory, policies, scope=True, pinned=bool(policies))
    state.guard_excluded_paths(Path("/tmp"), policies, pinned=bool(policies))
    with state.open_directory(directory, create=True):
        pass
    task_path = directory / "task.json"
    try:
        journal.publish(task_path, task)
    except FileExistsError:
        previous, _ = journal.read(task_path)
        legacy = {key: value for key, value in task.items() if key != "technical_limit"}
        if previous != task and not (technical_limit == 3 and previous == legacy):
            raise ValueError("Planner task differs from the original operation")
    locks = journal.repository_locks.paths(list(roots.values()), write=False)
    for lock in locks:
        state.guard_excluded_paths(Path(lock["path"]), policies, pinned=bool(policies))
    last_failure = None
    for attempt in range(technical_limit + 1):
        phase = "proposal" if attempt == 0 else "proposal-retry-" + str(attempt)
        observed = journal.inspect(directory, phase)
        if observed["status"] == "absent":
            diagnostic = directory / (phase + "-worker-stderr")
            if diagnostic.exists():
                with journal.open_regular(diagnostic) as handle:
                    error = handle.read().decode("utf-8", errors="replace")
                if error:
                    last_failure = "Planner worker failed before recording an operation"
                    continue
            worker = journal.start_worker(directory, phase, argv, str(project), prompt, locks=locks, deadline=deadline)
            if worker is not None:
                threading.Thread(target=worker.wait, daemon=True).start()
            observed = journal.inspect(directory, phase)
        if observed["status"] == "running":
            journal.start_worker(directory, phase, argv, str(project), prompt, locks=locks, deadline=deadline)
        elif observed["status"] in {"uncertain", "finished"}:
            journal.require_same_request(observed["intent"], argv, project, prompt, locks, None, deadline)
        if observed["status"] in {"absent", "running"}:
            return {"status": "running", "operation_dir": str(directory), "technical_retries_used": attempt}
        if observed["status"] == "uncertain":
            if observed.get("process", {}).get("status") == "exited":
                last_failure = "Planner process exited without a recorded result"
                continue
            return {"status": "uncertain", "operation_dir": str(directory), "observation": observed,
                    "technical_retries_used": attempt}
        if observed["result"].get("exit_code") != 0:
            last_failure = "Planner process failed"
            continue
        with journal.open_regular(directory / (phase + "-stdout")) as handle:
            output_bytes = handle.read()
        if hashlib.sha256(output_bytes).hexdigest() != observed["result"].get("stdout_sha256"):
            raise ValueError("Planner output changed after process observation")
        try:
            result = context_module.planner_result(host, output_bytes.decode("utf-8"), context)
        except (ValueError, UnicodeDecodeError) as error:
            last_failure = "Invalid planner response: " + str(error)
            continue
        if result["status"] == "proposed":
            proposal_path = directory / "proposal.json"
            try:
                journal.publish(proposal_path, result["proposal"])
            except FileExistsError:
                published, _ = journal.read(proposal_path)
                if published != result["proposal"]:
                    raise ValueError("Published planner proposal differs from its observed response")
            result["proposal_path"] = str(proposal_path)
        return {**result, "operation_dir": str(directory), "technical_retries_used": attempt}
    return {"status": "blocked", "operation_dir": str(directory), "reason": "Planner technical retry limit reached",
            "last_failure": last_failure, "technical_retries_used": technical_limit}
