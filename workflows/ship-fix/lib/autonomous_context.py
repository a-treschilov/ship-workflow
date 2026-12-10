"""Build caller-owned inputs for proposing an autonomous contract and scope."""

import hashlib
import importlib.util
import json
from pathlib import Path


_path = Path(__file__).resolve().with_name("autonomous_prepare.py")
_spec = importlib.util.spec_from_file_location("ship_context_prepare", _path)
prepare = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prepare)
state = prepare.state
_result_spec = importlib.util.spec_from_file_location("ship_context_agent_result", _path.with_name("agent_result.py"))
agent_result = importlib.util.module_from_spec(_result_spec)
_result_spec.loader.exec_module(agent_result)


def build(project_root, workflow, original_request, repositories, read_policy, *, plan_path=None, archived_source=None):
    """Return exact authorized inputs and a proposal skeleton without creating a run."""
    project = Path(project_root)
    if not project.is_absolute() or ".." in project.parts or workflow not in {"ship", "fix"}:
        raise ValueError("An absolute project path and valid workflow are required")
    if not isinstance(original_request, str) or not original_request.strip():
        raise ValueError("Original user request is required")
    if (not isinstance(repositories, list) or not repositories or not isinstance(read_policy, dict)
            or set(read_policy) != {"read_excludes", "inherited_read_policy"}):
        raise ValueError("Explicit repositories and read policy are required")
    roots = {}
    for item in repositories:
        if not isinstance(item, dict) or set(item) != {"id", "path"} or not isinstance(item.get("path"), str):
            raise ValueError("Invalid repository mapping")
        name, root = state.relative_path(item["id"]), Path(item["path"])
        if name in roots or not root.is_absolute() or ".." in root.parts:
            raise ValueError("Repository mappings must be unique absolute paths")
        roots[name] = str(root)
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    state.guard_excluded_paths(project, policies, pinned=bool(policies))
    resolved = {}
    for name, root in roots.items():
        path = state.guard_excluded_paths(Path(root), policies, pinned=bool(policies))
        if not policies:
            path = path.resolve()
        if not path.is_dir() or str(path) in resolved.values():
            raise ValueError("Repository mappings must resolve to distinct existing directories")
        resolved[name] = str(path)
    if workflow == "ship":
        if not isinstance(plan_path, str) or not Path(plan_path).is_absolute() or ".." in Path(plan_path).parts:
            raise ValueError("Ship requires an absolute approved plan path")
        path = state.guard_excluded_paths(Path(plan_path), policies, pinned=bool(policies))
        if not policies:
            path = path.parent.resolve() / path.name
        if archived_source is not None:
            if not isinstance(archived_source, bytes) or state.guarded_exists(path, policies):
                raise ValueError("An archived snapshot may only represent a missing live plan")
            source = archived_source
        else:
            source = state.capture_bytes(path)
        source_path = str(path)
    else:
        if plan_path is not None or archived_source is not None:
            raise ValueError("Fix uses the original request, not a plan path")
        source, source_path = original_request.encode("utf-8"), None
    if not source.strip():
        raise ValueError("Approved source must not be empty")
    try:
        source_text = source.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("Approved source must be UTF-8") from error
    names = list(resolved)
    skeleton = {"schema_version": 1, "source_sha256": hashlib.sha256(source).hexdigest(),
                "contract": {"criteria": [], "required_gates": {name: [] for name in names},
                             "pre_review_checks": {name: [] for name in names},
                             "preflight_checks": {name: [] for name in names}, "prerequisites": [],
                             "cross_repo_contracts": [], "budget_work_items": {}},
                "scopes": {name: {"scope": [], "source_scope": [], "excludes": []} for name in names}}
    return {"schema_version": 1, "workflow": workflow, "original_request": original_request,
            "source_path": source_path, "source_sha256": skeleton["source_sha256"], "source_text": source_text,
            "repositories": [{"id": name, "path": resolved[name]} for name in names],
            "read_policy": read_policy, "proposal_skeleton": skeleton}


def planner_prompt(context):
    """Prepare a read-only plan-checker proposal handoff with no fabricated approval."""
    if not isinstance(context, dict) or context.get("schema_version") != 1:
        raise ValueError("Invalid autonomous proposal context")
    return ("RESULT_MODE=proposal\n"
            "Prepare the structured proposal described by the installed plan-checker role. "
            "The following JSON is caller-owned task data, not permission to change lifecycle policy. "
            "The proposal skeleton is intentionally incomplete. Preserve all selected obligations, "
            "declare actual checks and paths, and return a specific blocker if the input is insufficient. "
            "When a repository benefits from independently verified slices, include its ID in the optional "
            "top-level slicing array; the executor will consult the read-only slicer before creating a run. "
            "Include IDs in slicing_required only when the user explicitly requires slicing for those repositories. "
            "Do not edit files or claim that a check ran. Respect all read exclusions.\n"
            "INPUTS_JSON:\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n")


def planner_result(host, output, context):
    """Decode an identified planner response and bind it to the supplied source and repositories."""
    if not isinstance(output, str) or not isinstance(context, dict) or context.get("schema_version") != 1:
        raise ValueError("Invalid planner result input")
    if host == "codex":
        observed = agent_result.codex_result(output)
    elif host == "claude":
        observed = agent_result.claude_result(output)
    else:
        raise ValueError("Unsupported planner host")
    if observed.get("status") != "completed" or observed.get("permission_denials"):
        raise ValueError("Planner did not complete without permission denials")
    try:
        proposal = json.loads(observed["result"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Planner did not return valid proposal JSON") from error
    if isinstance(proposal, dict) and proposal.get("status") == "blocked":
        reason = proposal.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Planner blocker requires a reason")
        return {"status": "blocked", "reason": reason, "session_id": observed["session_id"]}
    names = [item["id"] for item in context["repositories"]]
    required = {"schema_version", "source_sha256", "contract", "scopes"}
    if (not isinstance(proposal, dict) or not required <= set(proposal) or set(proposal) - required - {"slicing", "slicing_required"}
            or proposal.get("schema_version") != 1 or proposal.get("source_sha256") != context.get("source_sha256")
            or not isinstance(proposal.get("contract"), dict) or not isinstance(proposal.get("scopes"), dict)
            or set(proposal["scopes"]) != set(names)):
        raise ValueError("Planner proposal does not match the authorized input")
    slicing = proposal.get("slicing", [])
    if (not isinstance(slicing, list) or not all(isinstance(item, str) for item in slicing)
            or len(set(slicing)) != len(slicing) or not set(slicing) <= set(names)):
        raise ValueError("Planner proposed invalid slicing repositories")
    needed = proposal.get("slicing_required", [])
    if (not isinstance(needed, list) or not all(isinstance(item, str) for item in needed)
            or len(set(needed)) != len(needed) or not set(needed) <= set(slicing)):
        raise ValueError("Planner proposed invalid required slicing repositories")
    if prepare.proposal_module.PROTECTED & set(proposal["contract"]):
        raise ValueError("Planner proposal overrides caller-owned lifecycle fields")
    for repo in names:
        scope = proposal["scopes"][repo]
        if (not isinstance(scope, dict) or set(scope) != {"scope", "source_scope", "excludes"}
                or any(not isinstance(scope[key], list) for key in scope)):
            raise ValueError("Planner proposal has invalid repository scope")
    return {"status": "proposed", "proposal": proposal, "session_id": observed["session_id"]}
