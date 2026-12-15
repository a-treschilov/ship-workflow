"""Prepare a bound run from a proposal supplied by the calling orchestrator."""

from datetime import datetime, timezone
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_prepare_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


proposal_module = load("autonomous_proposal")
publication = load("autonomous_publication")
existing = load("autonomous_existing")
state = proposal_module.state
HELPER = ".agents/workflows/ship-fix/scripts/ship_state.py"


class InvalidProposal(ValueError):
    """The proposed contract failed validation before run creation."""


def require_host_executable(executable, repositories, read_policy):
    path = Path(executable)
    if not path.is_absolute() or ".." in path.parts or not isinstance(repositories, list) or not repositories:
        raise ValueError("An absolute host executable and repository mapping are required")
    if not isinstance(read_policy, dict) or set(read_policy) != {"read_excludes", "inherited_read_policy"}:
        raise ValueError("An explicit caller-owned read policy is required")
    roots = {}
    for item in repositories:
        if not isinstance(item, dict) or set(item) != {"id", "path"} or not isinstance(item.get("path"), str):
            raise ValueError("Invalid repository mapping")
        name = state.relative_path(item["id"])
        if name in roots or not Path(item["path"]).is_absolute() or ".." in Path(item["path"]).parts:
            raise ValueError("Invalid repository mapping")
        roots[name] = item["path"]
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    checked = state.guard_excluded_paths(path, policies, pinned=bool(policies))
    if not checked.is_file() or not os.access(checked, os.X_OK):
        raise ValueError("Selected host executable is missing or not executable")


def prepare(project_root, run_dir, workflow, original_request, authorization, approved_at, repositories, read_policy,
            proposal_path, *, plan_path=None, new_run_check=None, require_automatable_checks=False, deadline_at=None,
            slicer_resolver=None):
    """Compile and publish a proposal without dispatching an author or checker."""
    project, run, proposal_file = Path(project_root), Path(run_dir), Path(proposal_path)
    if (not project.is_absolute() or not run.is_absolute() or not proposal_file.is_absolute()
            or any(".." in path.parts for path in (project, run, proposal_file))):
        raise ValueError("Preparation requires absolute canonical paths")
    if workflow not in {"ship", "fix"} or run.parent != project / "plans" / ("." + workflow + "-runs"):
        raise ValueError("Run must be directly under the selected project workflow directory")
    state.relative_path(run.name)
    if (not isinstance(original_request, str) or not original_request.strip()
            or not isinstance(authorization, str) or not authorization.strip() or not isinstance(approved_at, str)):
        raise ValueError("Original request and explicit autonomy authorization are required")
    try:
        timestamp = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid autonomy authorization time") from error
    if timestamp.tzinfo is None or timestamp.utcoffset() is None or timestamp > datetime.now(timezone.utc):
        raise ValueError("Autonomy authorization time must be known and not in the future")
    if (not isinstance(repositories, list) or not repositories or not isinstance(read_policy, dict)
            or set(read_policy) != {"read_excludes", "inherited_read_policy"}):
        raise ValueError("Preparation requires explicit repositories and read policy")
    roots = {}
    for item in repositories:
        if not isinstance(item, dict) or set(item) != {"id", "path"} or not isinstance(item.get("path"), str):
            raise ValueError("Invalid repository mapping")
        name = state.relative_path(item["id"])
        if name in roots or not Path(item["path"]).is_absolute() or ".." in Path(item["path"]).parts:
            raise ValueError("Invalid repository mapping")
        roots[name] = item["path"]
    policy_input = {"repo_paths": roots, "read_excludes": read_policy["read_excludes"]}
    if read_policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = state.read_policy_input(policy_input)
    state.guard_excluded_paths(project / HELPER, policies, pinned=bool(policies))
    source = state.guard_excluded_paths(proposal_file, policies, pinned=bool(policies))
    state.guard_excluded_paths(project, policies, pinned=bool(policies))
    state.guard_excluded_paths(run, policies, pinned=bool(policies))
    if not policies:
        source = source.parent.resolve() / source.name
    proposal = json.loads(state.capture_bytes(source))
    resolved_repositories = []
    for item in repositories:
        root = state.guard_excluded_paths(Path(item["path"]), policies, pinned=bool(policies))
        if not policies:
            root = root.resolve()
        resolved_repositories.append({"id": item["id"], "path": str(root)})
    plan_bytes = None
    if workflow == "ship":
        if not isinstance(plan_path, str) or not Path(plan_path).is_absolute() or ".." in Path(plan_path).parts:
            raise ValueError("Ship requires an absolute approved plan path")
        guarded_plan = state.guard_excluded_paths(Path(plan_path), policies, pinned=bool(policies))
        if not policies:
            guarded_plan = guarded_plan.parent.resolve() / guarded_plan.name
        plan_bytes = state.capture_bytes(guarded_plan)
        plan_path = str(guarded_plan)
    elif plan_path is not None:
        raise ValueError("Fix does not accept a plan path")
    rubrics = {}
    for item in resolved_repositories:
        result = subprocess.run([sys.executable, "-I", "-B", HELPER, "review-rubric", "--repo-path", item["path"]],
                                cwd=project, capture_output=True, text=True, errors="replace")
        if result.returncode:
            raise ValueError("Review rubric selection failed: " + (result.stderr or result.stdout).strip())
        rubric = json.loads(result.stdout)
        rubrics[item["id"]] = rubric.get("ids") if isinstance(rubric, dict) else None
    metadata_path = state.guard_excluded_paths(run / "run.json", policies, pinned=bool(policies))
    # Serialize discovery and publication across both ship and fix run groups;
    # otherwise simultaneous preparations can each miss the other's budget.
    parent = state.guard_excluded_paths(project / "plans", policies, pinned=bool(policies))
    with state.open_directory(parent, create=True) as directory:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            effective_authorization, effective_approved_at = authorization, approved_at
            if state.guarded_exists(metadata_path, policies):
                metadata = json.loads(state.capture_bytes(metadata_path))
                if (isinstance(metadata, dict) and metadata.get("run_id") == run.name and metadata.get("workflow") == workflow
                        and metadata.get("repos") == [item["id"] for item in resolved_repositories]
                        and metadata.get("description") == original_request
                        and (workflow != "ship" or metadata.get("plan_path") == plan_path)
                        and isinstance(metadata.get("autonomy_bootstrap_approved_at"), str)
                        and isinstance(metadata.get("autonomy_bootstrap_authorization"), str)):
                    effective_authorization = metadata["autonomy_bootstrap_authorization"]
                    effective_approved_at = metadata["autonomy_bootstrap_approved_at"]
            try:
                candidate = proposal_module.compile_candidate(str(project), str(run), workflow, original_request,
                    effective_authorization, effective_approved_at, resolved_repositories, rubrics, read_policy, proposal,
                    plan_path=plan_path, approved_plan=plan_bytes, deadline_at=deadline_at)
            except ValueError as error:
                raise InvalidProposal(str(error)) from error
            if proposal.get("slicing"):
                if slicer_resolver is None:
                    raise InvalidProposal("A slicer recommendation requires the autonomous slicer executor")
                if not state.guarded_exists(metadata_path, policies):
                    previous = existing.find(project, run, candidate)
                    if previous is not None:
                        return previous
                    try:
                        existing.workflow.contract(str(run / "contract.json"), draft=candidate["contract"],
                                                   bootstrap_source=plan_bytes if workflow == "ship" else None)
                    except ValueError as error:
                        raise InvalidProposal(str(error)) from error
                if new_run_check is not None:
                    new_run_check()
                try:
                    resolved = slicer_resolver(candidate)
                except ValueError as error:
                    raise InvalidProposal("Slicer validation failed: " + str(error)) from error
                if not isinstance(resolved, dict) or resolved.get("status") not in {"ready", "running", "uncertain", "blocked"}:
                    raise ValueError("Invalid autonomous slicer result")
                if resolved["status"] != "ready":
                    if resolved.get("stage") != "slicer":
                        raise ValueError("Slicer result lacks its stage")
                    return resolved
                candidate = resolved["candidate"]
            if not state.guarded_exists(metadata_path, policies):
                if state.guarded_exists(run, policies):
                    raise ValueError("Run directory exists without bound metadata; refusing to reuse it")
                previous = existing.find(project, run, candidate)
                if previous is not None:
                    return previous
                try:
                    existing.workflow.contract(str(run / "contract.json"), draft=candidate["contract"],
                                               bootstrap_source=plan_bytes if workflow == "ship" else None)
                except ValueError as error:
                    raise InvalidProposal(str(error)) from error
                if require_automatable_checks:
                    if (len(candidate["contract"]["repos"]) > 1 and not candidate["contract"].get("independent_repos")
                            and not existing.workflow.repo_handoffs.supports_autonomous(candidate["contract"])):
                        raise InvalidProposal("Autonomous cross-repository build and sync are not implemented; "
                            "declare independent_repos only when independent execution is established by the input")
                    unsupported = [f"{repo}/{group}/{check['id']}"
                                   for repo in candidate["contract"]["repos"]
                                   for group in ("preflight_checks", "pre_review_checks", "required_gates")
                                   for check in candidate["contract"][group][repo]
                                   if not ((check.get("kind") == "empirical" and (
                                       isinstance(check.get("argv"), list) or isinstance(check.get("command"), str)))
                                       or check.get("kind") == "static")]
                    if unsupported:
                        raise InvalidProposal("Autonomous execution cannot run these checks: " + ", ".join(unsupported)
                            + "; provide equivalent independently executable checks only when justified by the input")
                if new_run_check is not None:
                    new_run_check()
                argv = [sys.executable, "-I", "-B", HELPER, "init-run", "--run-dir", str(run), "--workflow", workflow,
                        "--description", original_request, "--autonomy-bootstrap-sha256", candidate["bootstrap_sha256"],
                        "--autonomy-bootstrap-approved-at", effective_approved_at,
                        "--autonomy-bootstrap-authorization", effective_authorization]
                for item in resolved_repositories:
                    argv += ["--repo", item["id"]]
                if plan_path is not None:
                    argv += ["--plan-path", plan_path]
                result = subprocess.run(argv, cwd=project, capture_output=True, text=True, errors="replace")
                if result.returncode and not state.guarded_exists(metadata_path, policies):
                    raise ValueError("Run initialization failed: " + (result.stderr or result.stdout).strip())
            else:
                metadata = json.loads(state.capture_bytes(metadata_path))
                required = [run / "contract.json", run / "inputs/autonomy-bootstrap.json"]
                required += [run / "inputs" / ("autonomy-scope-" + state.digest(name) + ".json")
                             for name in candidate["scope_descriptors"]]
                if workflow == "ship":
                    required.append(run / "approved-plan.md")
                complete = all(state.guarded_exists(state.guard_excluded_paths(path, policies, pinned=bool(policies)), policies)
                               for path in required)
                if complete or (isinstance(metadata, dict)
                                and metadata.get("autonomy_bootstrap_sha256") != candidate["bootstrap_sha256"]):
                    previous = existing.find(project, run, candidate, include_target=True)
                    if previous is not None and previous.get("contract_path") == str(run / "contract.json"):
                        return previous
            return publication.publish_candidate(project, run, candidate)
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)
