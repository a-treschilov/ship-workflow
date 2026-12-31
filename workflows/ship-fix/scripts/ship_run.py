#!/usr/bin/env python3
"""Prepare, propose and control supported detached autonomous runs.

Proposal extraction is delegated to a read-only role and remains untrusted
until normal contract validation and independent acceptance.
"""

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import unicodedata


def guard_initial_imports(repositories, read_policy):
    """Reject policy intersections before loading any project bootstrap module.

    This conservative precheck refuses symlinked policy roots and helper paths;
    the full guarded resolver becomes available only after bootstrap is imported.
    """
    if not isinstance(repositories, list) or not repositories or not isinstance(read_policy, dict) or set(read_policy) != {
            "read_excludes", "inherited_read_policy"}:
        raise ValueError("Explicit repositories and read policy are required")

    def relative(value):
        if not isinstance(value, str) or not value:
            raise ValueError("Invalid repository or read_excludes path")
        path = PurePosixPath(value)
        if (path.is_absolute() or ".." in path.parts or ".git" in path.parts
                or str(path) != value or value == "."):
            raise ValueError("Invalid repository or read_excludes path")

    def absolute(value):
        if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
            raise ValueError("Invalid repository path")

    roots = {}
    for item in repositories:
        if (not isinstance(item, dict) or set(item) != {"id", "path"}
                or not isinstance(item["id"], str) or not isinstance(item["path"], str)
                or item["id"] in roots):
            raise ValueError("Invalid repository mapping")
        relative(item["id"])
        absolute(item["path"])
        roots[item["id"]] = item["path"]
    exclusions = []

    def collect(mapping, excluded):
        if not isinstance(mapping, dict) or not isinstance(excluded, dict):
            raise ValueError("Invalid read_excludes")
        for name, root in mapping.items():
            relative(name)
            absolute(root)
        for name, entries in excluded.items():
            root = mapping.get(name)
            if not isinstance(root, str) or not Path(root).is_absolute() or ".." in Path(root).parts:
                raise ValueError("Invalid read_excludes repository")
            if not isinstance(entries, list):
                raise ValueError("Invalid read_excludes")
            for entry in entries:
                relative(entry)
                exclusions.append((Path(root), Path(root) / entry))

    collect(roots, read_policy["read_excludes"])
    inherited = read_policy["inherited_read_policy"]
    if inherited is not None:
        if not isinstance(inherited, dict) or set(inherited) != {"repo_paths", "read_excludes"}:
            raise ValueError("Invalid inherited read policy")
        collect(inherited["repo_paths"], inherited["read_excludes"])
    if not exclusions:
        return

    def key(path):
        parts = path.parts
        return ("/", *(unicodedata.normalize("NFD", part).casefold() for part in parts[1:]))

    def guard(path, *, scope=False):
        candidate = key(path)
        for root, excluded in exclusions:
            protected = key(excluded)
            common = min(len(candidate), len(protected))
            if candidate[:common] == protected[:common] and (scope or len(candidate) >= len(protected)):
                raise ValueError("Path intersects read_excludes")
            suffix = tuple(unicodedata.normalize("NFD", part).casefold()
                           for part in excluded.relative_to(root).parts)
            if len(candidate) >= len(suffix) and candidate[-len(suffix):] == suffix:
                raise ValueError("Path may intersect read_excludes through an alias")

    def directory(path):
        path = Path(path)
        if not path.is_absolute():
            raise ValueError("Absolute helper and policy paths are required")
        fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        current = Path(path.anchor)
        trace = [(current, os.fstat(fd))]
        try:
            for part in path.parts[1:]:
                current /= part
                guard(current)
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
                trace.append((current, os.fstat(fd)))
            return fd, trace
        except BaseException:
            os.close(fd)
            raise

    roots = []
    for root, excluded in exclusions:
        fd, trace = directory(root)
        os.close(fd)
        roots.append((root, excluded, trace))
    # A symlink in an exclusion's parent can name a helper through a different
    # path. Inspect only parents: the excluded entry itself remains unopened.
    for _, excluded in exclusions:
        try:
            fd, _ = directory(excluded.parent)
        except FileNotFoundError:
            continue
        os.close(fd)
    entrypoint = Path(__file__).absolute()
    installation = entrypoint.parent.parent
    for tree in (installation / "lib", installation / "scripts"):
        guard(tree, scope=True)
        fd, trace = directory(tree)
        try:
            for root, excluded, root_trace in roots:
                for root_prefix, root_stat in root_trace:
                    for tree_prefix, tree_stat in trace:
                        if not os.path.samestat(root_stat, tree_stat):
                            continue
                        protected = key(Path("/") / root.relative_to(root_prefix) / excluded.relative_to(root))
                        candidate = key(Path("/") / tree.relative_to(tree_prefix))
                        common = min(len(protected), len(candidate))
                        if protected[:common] == candidate[:common]:
                            raise ValueError("Helper tree intersects read_excludes through an alias")
            if tree == entrypoint.parent and not stat.S_ISREG(os.stat(entrypoint.name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError("Symlinked entry point requires reconciliation")
            for name in os.listdir(fd):
                if any(unicodedata.normalize("NFD", name).casefold()
                       == unicodedata.normalize("NFD", excluded.name).casefold() for _, excluded in exclusions):
                    raise ValueError("Helper name may intersect read_excludes through an alias")
                if name.casefold().endswith(".py") and stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    raise ValueError("Symlinked helper modules require reconciliation")
                if name.casefold() == "__pycache__":
                    cache = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        for item in os.listdir(cache):
                            if any(unicodedata.normalize("NFD", item).casefold()
                                   == unicodedata.normalize("NFD", excluded.name).casefold()
                                   for _, excluded in exclusions):
                                raise ValueError("Helper bytecode may intersect read_excludes through an alias")
                            if item.casefold().endswith(".pyc") and stat.S_ISLNK(
                                    os.stat(item, dir_fd=cache, follow_symlinks=False).st_mode):
                                raise ValueError("Symlinked helper bytecode requires reconciliation")
                    finally:
                        os.close(cache)
        finally:
            os.close(fd)


def supervisor_module():
    path = Path(__file__).resolve().parent.parent / "lib" / "autonomous_supervisor.py"
    spec = importlib.util.spec_from_file_location("ship_run_supervisor", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def preparation_module():
    path = Path(__file__).resolve().parent.parent / "lib" / "autonomous_prepare.py"
    spec = importlib.util.spec_from_file_location("ship_run_preparation", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def context_module():
    path = Path(__file__).resolve().parent.parent / "lib" / "autonomous_context.py"
    spec = importlib.util.spec_from_file_location("ship_run_context", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def planner_module():
    path = Path(__file__).resolve().parent.parent / "lib" / "autonomous_planner.py"
    spec = importlib.util.spec_from_file_location("ship_run_planner", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bootstrap_module():
    path = Path(__file__).resolve().parent.parent / "lib" / "autonomous_bootstrap.py"
    spec = importlib.util.spec_from_file_location("ship_run_bootstrap", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def contract_path(text, *, reject_symlink=False):
    path = Path(text)
    if not path.is_absolute() or path.name != "contract.json" or ".." in path.parts:
        raise ValueError("An absolute contract.json path is required")
    # A direct command has no independently supplied inherited policy. Do
    # not follow a contract entry retargeted to a different file before the
    # controller has established its policy and original selection.
    if reject_symlink and path.is_symlink():
        raise ValueError("Symlinked contract requires reconciliation")
    return path.parent.resolve() / path.name


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    context = commands.add_parser("proposal-context", help="Read exact inputs for a proposed contract without creating a run")
    context.add_argument("--workflow", choices=("ship", "fix"), required=True)
    context.add_argument("--request", required=True, help="Exact original user request")
    context.add_argument("--repositories", required=True, help="Caller-owned JSON array of {id,path} objects")
    context.add_argument("--read-policy", required=True, help="Caller-owned JSON object with read_excludes and inherited_read_policy")
    context.add_argument("--plan-path", help="Absolute approved plan path for ship")
    context.add_argument("--format", choices=("json", "prompt"), default="json")
    propose = commands.add_parser("propose", help="Start or observe a read-only proposal operation")
    propose.add_argument("--workflow", choices=("ship", "fix"), required=True)
    propose.add_argument("--request", required=True, help="Exact original user request")
    propose.add_argument("--repositories", required=True, help="Caller-owned JSON array of {id,path} objects")
    propose.add_argument("--read-policy", required=True, help="Caller-owned JSON object with read_excludes and inherited_read_policy")
    propose.add_argument("--plan-path", help="Absolute approved plan path for ship")
    propose.add_argument("--host", choices=("codex", "claude"), required=True)
    propose.add_argument("--executable", required=True, help="Absolute path to the selected host executable")
    auto_status = commands.add_parser("auto-status", help="Observe a bootstrap without rereading the original plan")
    auto_status.add_argument("--bootstrap-dir", required=True)
    auto_status.add_argument("--repositories", required=True, help="Original JSON array of {id,path} objects")
    auto_status.add_argument("--read-policy", required=True, help="Original JSON read policy")
    auto_status.add_argument("--target-contract", help="Original absolute contract path independently retained by the host")
    auto_status.add_argument("--target-sha256", help="Original selected contract SHA-256 independently retained by the host")
    auto_status.add_argument("--controller-config-sha256", help="Original controller configuration SHA-256 retained from start")
    for name in ("prepare", "launch", "auto-step", "auto"):
        prepare = commands.add_parser(name)
        prepare.add_argument("--workflow", choices=("ship", "fix"), required=True)
        prepare.add_argument("--run-dir", required=True)
        if name not in {"auto-step", "auto"}:
            prepare.add_argument("--proposal", required=True)
        prepare.add_argument("--request", required=True, help="Exact original user request")
        prepare.add_argument("--authorization", required=True, help="Explicit user autonomy authorization")
        prepare.add_argument("--approved-at", required=True, help="Actual authorization timestamp with timezone")
        prepare.add_argument("--repositories", required=True, help="Caller-owned JSON array of {id,path} objects")
        prepare.add_argument("--read-policy", required=True, help="Caller-owned JSON object with read_excludes and inherited_read_policy")
        prepare.add_argument("--plan-path", help="Absolute approved plan path for ship")
        if name in {"launch", "auto-step", "auto"}:
            prepare.add_argument("--host", choices=("codex", "claude"), required=True)
            prepare.add_argument("--executable", required=True, help="Absolute path to the selected host executable")
        if name == "auto-step":
            prepare.add_argument("--proposal-revision", type=int, default=0, help=argparse.SUPPRESS)
            prepare.add_argument("--proposal-feedback", help=argparse.SUPPRESS)
            prepare.add_argument("--proposal-retry-limit", type=int, default=3, help=argparse.SUPPRESS)
            prepare.add_argument("--proposal-deadline", help=argparse.SUPPRESS)
    for name in ("start", "status", "resume", "stop"):
        description = ("Supply all four original selection and policy options together for bound observation."
                       if name == "status" else
                       "Supply all four original selection and policy options together to reobserve a stopped "
                       "operation or continue an eligible recorded correction. Check status for the "
                       "permitted action; the original deadline and budgets still apply."
                       if name == "resume" else None)
        command = commands.add_parser(name, description=description)
        command.add_argument("--contract", required=True, help="Absolute path to the prepared contract.json")
        if name == "start":
            command.add_argument("--host", choices=("codex", "claude"), required=True)
            command.add_argument("--executable", required=True, help="Absolute path to the selected host executable")
        if name in {"status", "resume"}:
            command.add_argument("--contract-sha256", help="Original selected contract SHA-256 retained by the host")
            command.add_argument("--controller-config-sha256", help="Original controller configuration SHA-256 retained from start")
            command.add_argument("--repositories", help="Original JSON array of {id,path} objects")
            command.add_argument("--read-policy", help="Original JSON read policy")
    recovery = commands.add_parser("recover-preflight", help="Record a bounded preflight recheck after an environment correction",
                                   description="For an existing controller, supply all four original selection and policy options. "
                                   "A correction authorizes a recheck, not a pass, and retains the original run and budget.")
    recovery.add_argument("--contract", required=True, help="Absolute path to the prepared contract.json")
    recovery.add_argument("--repo", required=True)
    recovery.add_argument("--reason", required=True, help="Describe the correction that warrants a recheck")
    recovery.add_argument("--contract-sha256", help="Original selected contract SHA-256 retained by the host")
    recovery.add_argument("--controller-config-sha256", help="Original controller configuration SHA-256 retained from start")
    recovery.add_argument("--repositories", help="Original JSON array of {id,path} objects")
    recovery.add_argument("--read-policy", help="Original JSON read policy")
    recovery = commands.add_parser("recover", help="Record a bounded recovery after correcting a diagnosed blocker",
                                   description="Recheck a recorded dependency or retired author or reviewer host executable "
                                   "after a concrete correction. Existing controllers require all four original selection "
                                   "and policy options; repeated requests join the recorded recovery when possible.")
    recovery.add_argument("--contract", required=True, help="Absolute path to the prepared contract.json")
    recovery.add_argument("--blocker", required=True, help="Blocker identifier reported by status")
    recovery.add_argument("--reason", required=True, help="Describe the concrete correction")
    recovery.add_argument("--contract-sha256", help="Original selected contract SHA-256 retained by the host")
    recovery.add_argument("--controller-config-sha256", help="Original controller configuration SHA-256 retained from start")
    recovery.add_argument("--repositories", help="Original JSON array of {id,path} objects")
    recovery.add_argument("--read-policy", help="Original JSON read policy")
    return result


def unverified(result, error, diagnosis=None):
    recorded_reason = result.get("reason")
    current = {**result, "status": result.get("status") if result.get("status") in {"running", "stopping"} else "uncertain",
               "reconciliation_required": True,
               "reason": "Controller diagnosis requires reconciliation: " + str(error)}
    if recorded_reason is not None:
        current["recorded_reason"] = recorded_reason
    response = result.get("bootstrap_response")
    conflict_reason = (result.get("reason") if result.get("stage") == "bootstrap"
                       and isinstance(response, dict) and response.get("status") == "completed"
                       and isinstance(result.get("controller_observation"), dict) else None)
    if conflict_reason:
        current["bootstrap_reason"] = conflict_reason
    if diagnosis is None:
        detail = result
        layers = []
        deadlines = []
        deadline_audit_error = None
        controller_reason = None
        while True:
            layers.append(detail)
            deadlines.extend(detail[key] for key in ("deadline_at", "bootstrap_deadline_at") if key in detail)
            if detail.get("deadline_audit_error"):
                deadline_audit_error = str(detail["deadline_audit_error"])
            nested = detail.get("last_result")
            response = detail.get("bootstrap_response")
            if (not isinstance(nested, dict) and detail.get("stage") == "bootstrap"
                    and detail.get("status") in {"running", "uncertain"} and isinstance(response, dict)
                    and response.get("status") == "completed"):
                nested = detail.get("controller_observation")
                if isinstance(nested, dict) and nested.get("reason"):
                    controller_reason = nested["reason"]
            if not isinstance(nested, dict):
                break
            detail = nested
        scope_keys = ("stage", "repo", "slice_id", "phase_id")
        context_layer, detail = max(enumerate(layers), key=lambda item: (sum(item[1].get(key) is not None for key in scope_keys), item[0]))
        revalidation = next(((index, layer) for index, layer in enumerate(layers)
                             if layer.get("completion_revalidation") is True), None)
        if revalidation is not None:
            context_layer, detail = revalidation
        def recorded_budgets(layer):
            budgets = {}
            for name in ("technical_retries", "scope_reconciliation_retries", "preflight_recovery_retries",
                         "recovery_retries", "controller_retries"):
                used, limit = layer.get(name + "_used"), layer.get(name + "_limit")
                if type(used) is int and type(limit) is int and 0 <= used <= limit:
                    budgets[name] = {"used": used, "limit": limit, "remaining": limit - used}
            precheck = layer.get("precheck")
            if isinstance(precheck, dict):
                if "used_passes" not in precheck and isinstance(precheck.get("budget"), dict):
                    precheck = precheck["budget"]
                used, limit, remaining = (precheck.get("used_passes"), precheck.get("limit"),
                                          precheck.get("remaining_passes"))
                if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
                    budgets["review_fix"] = {"used": used, "limit": limit, "remaining": remaining}
                    for source, target in (("reserved_passes", "reserved"),
                                           ("historical_used_passes", "historical_used"),
                                           ("cumulative_used_passes", "cumulative_used")):
                        value = precheck.get(source)
                        if type(value) is int and value >= 0:
                            budgets["review_fix"][target] = value
                gate = precheck.get("gate_fix_budget")
                if isinstance(gate, dict):
                    used, limit, remaining = (gate.get("cumulative_used_attempts"), gate.get("limit"),
                                              gate.get("remaining_attempts"))
                    if all(type(item) is int and item >= 0 for item in (used, limit, remaining)):
                        budgets["gate_fix"] = {"used": used, "limit": limit, "remaining": remaining}
            return budgets
        budgets = recorded_budgets(detail)
        evidence_keys = ("state_path", "review_path", "assessment_path", "evidence_paths", "checks", "gate_results",
                         "repairable_failures", "diagnostic", "failure", "digest", "precheck", "scenario_observation",
                         "dependency_observation", "check_id", "blocker", "failed_phase_id", "attribution_path",
                         "attribution_sha256", "routing", "reservation_path", "authorization_path", "authorization_sha256",
                         "handoff_observations", "handoff_path", "handoff_sha256", "diagnostic_path", "descriptor_path",
                         "controller_recovery_path", "gate_path", "publication_path", "unresolved_operations",
                         "controller_observations", "bootstrap_target_receipt", "bootstrap_response", "bootstrap_observation",
                         "controller_observation")
        wrapper_evidence_keys = ("unresolved_operations", "controller_observations", "bootstrap_target_receipt",
                                 "bootstrap_response", "bootstrap_observation", "controller_observation")
        contexts = [{"layer": index, **{key: layer[key] for key in scope_keys if layer.get(key) is not None},
                     **({"reason": layer["reason"]} if layer.get("reason") else {}), "budgets": recorded_budgets(layer),
                     "evidence": {key: layer[key] for key in evidence_keys if key in layer and key not in wrapper_evidence_keys}}
                    for index, layer in enumerate(layers)
                    if (any(layer.get(key) is not None for key in scope_keys) or layer.get("reason") or recorded_budgets(layer)
                        or any(key in layer for key in evidence_keys if key not in wrapper_evidence_keys))]
        last_result_reason = next((layer["reason"] for layer in reversed(layers[1:]) if layer.get("reason")), None)
        unresolved_lists = [layer["unresolved_operations"] for layer in layers
                            if isinstance(layer.get("unresolved_operations"), list)]
        unresolved = [item for entries in unresolved_lists for item in entries]
        def unconfirmed_observation(observation):
            if not isinstance(observation, dict):
                return False
            process = observation.get("process")
            process_status = process.get("status") if isinstance(process, dict) else None
            return (process_status == "running" or
                    (observation.get("status") in {"running", "uncertain"} and process_status != "exited"))
        def unresolved_live(item):
            if not isinstance(item, dict):
                return False
            observation = item.get("observation")
            process = observation.get("process") if isinstance(observation, dict) else None
            if (isinstance(observation, dict) and observation.get("status") != "finished"
                    and isinstance(process, dict) and process.get("status") == "exited"):
                return False
            return item.get("error") == "Worker outcome is unconfirmed" or unconfirmed_observation(observation)
        unconfirmed = any(unresolved_live(item) for item in unresolved)
        unconfirmed = unconfirmed or any(unconfirmed_observation(layer.get(key))
                                         for layer in layers for key in ("observation", "dependency_observation"))
        busy_controls = [(index, layer) for index, layer in enumerate(layers)
                         if layer.get("status") in {"running", "stopping", "uncertain"}
                         and layer.get("reason") == "Supervisor control operation is in progress"]
        unconfirmed = unconfirmed or bool(busy_controls)
        bare_operations = [(index, layer) for index, layer in enumerate(layers)
                           if (index > 0 or layer.get("status") == "running" or layer.get("reason") in
                               {"Bootstrap worker outcome requires reconciliation", "Bootstrap worker has no confirmed terminal evidence"}
                               or (layer.get("status") == "uncertain" and isinstance(layer.get("dependency_observation"), dict)
                                   and layer["dependency_observation"].get("operation") != layer.get("phase_id")))
                           and layer.get("status") in {"running", "uncertain"} and isinstance(layer.get("phase_id"), str)
                           and not isinstance(layer.get("observation"), dict)
                           and (not isinstance(layer.get("dependency_observation"), dict)
                                or layer["dependency_observation"].get("operation") != layer["phase_id"])]
        unconfirmed = unconfirmed or bool(bare_operations)
        busy_locks = [(index, layer) for index, layer in enumerate(layers)
                      if layer.get("status") == "running" and layer.get("reason") in
                      {"Check worker lock is busy", "Slice check worker lock is busy"}]
        unconfirmed = unconfirmed or bool(busy_locks)
        active_operations = [{"layer": index, "kind": key,
                              "operation": observation.get("operation") or (layer.get("phase_id") if key == "observation" else None),
                              "scope": {name: layer[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in layer},
                              "observation": observation}
                             for index, layer in enumerate(layers) for key in ("observation", "dependency_observation")
                             if isinstance((observation := layer.get(key)), dict) and unconfirmed_observation(observation)]
        active_operations.extend({"layer": index, "kind": "phase", "operation": layer["phase_id"],
                                  "scope": {name: layer[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in layer},
                                  "observation": None} for index, layer in bare_operations)
        active_operations.extend({"layer": index, "kind": "worker-lock", "operation": layer.get("phase_id"),
                                  "scope": {name: layer[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in layer},
                                  "reason": layer["reason"], "observation": None} for index, layer in busy_locks)
        active_operations.extend({"layer": index, "kind": "controller-control", "operation": None,
                                  "reason": layer["reason"], "observation": None} for index, layer in busy_controls)
        uncertain_operations = []
        def collect_uncertain(node, index, **provenance):
            def add(kind, operation, observation):
                process = observation.get("process") if isinstance(observation, dict) else None
                if (isinstance(observation, dict) and observation.get("status") != "finished"
                        and isinstance(process, dict) and process.get("status") == "exited"):
                    uncertain_operations.append({"layer": index, "kind": kind, "operation": operation,
                                                 "observation": observation, **provenance})
            for key in ("observation", "dependency_observation"):
                observation = node.get(key)
                operation = observation.get("operation") if isinstance(observation, dict) else None
                add(key, operation or (node.get("phase_id") if key == "observation" else None), observation)
            items = node.get("unresolved_operations")
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        add("unresolved", item.get("operation"), item.get("observation"))
        for index, layer in enumerate(layers):
            collect_uncertain(layer, index)
            if (index > 0 and layer.get("status") == "completed" and isinstance(layer.get("phase_id"), str)
                    and any(ancestor.get("completion_revalidation") is True for ancestor in layers[:index])):
                uncertain_operations.append({"layer": index, "kind": "revalidated-phase",
                                             "operation": layer["phase_id"], "observation": layer.get("observation")})
            items = layer.get("unresolved_operations")
            if isinstance(items, list):
                for item in items:
                    if unresolved_live(item):
                        active_operations.append({"layer": index, "kind": "unresolved", "operation": item.get("operation"),
                                                  "observation": item.get("observation"), "reason": item.get("error")})
            controllers = layer.get("controller_observations")
            if not isinstance(controllers, list):
                continue
            for entry in controllers:
                if not isinstance(entry, dict):
                    continue
                node, seen, depth = entry.get("controller"), set(), 0
                controller_contract = node.get("contract_path") if isinstance(node, dict) else None
                controller_digest = node.get("controller_contract_sha256") if isinstance(node, dict) else None
                while isinstance(node, dict):
                    if id(node) in seen or depth >= 256:
                        active_operations.append({"layer": index, "kind": "unverified-controller", "operation": None,
                                                  "bootstrap_operation": entry.get("operation")})
                        break
                    seen.add(id(node))
                    collect_uncertain(node, index, bootstrap_operation=entry.get("operation"),
                                      controller_layer=depth)
                    scope = {name: node[name] for name in ("stage", "repo", "slice_id", "phase_id") if name in node}
                    def add_active(kind, operation, observation=None, reason=None):
                        active_operations.append({"layer": index, "controller_layer": depth, "kind": kind,
                                                  "operation": operation, "bootstrap_operation": entry.get("operation"),
                                                  "controller_contract": controller_contract,
                                                  "controller_contract_sha256": controller_digest,
                                                  "scope": scope, "observation": observation, "reason": reason})
                    for key in ("observation", "dependency_observation"):
                        observation = node.get(key)
                        if unconfirmed_observation(observation):
                            operation = observation.get("operation") or (node.get("phase_id") if key == "observation" else None)
                            add_active(key, operation, observation)
                    items = node.get("unresolved_operations")
                    if isinstance(items, list):
                        for item in items:
                            if unresolved_live(item):
                                add_active("unresolved", item.get("operation"), item.get("observation"), item.get("error"))
                    if node.get("status") in {"running", "stopping"}:
                        add_active("controller-phase" if depth and node.get("phase_id") else "controller", node.get("phase_id"))
                    elif (node.get("status") == "uncertain" and
                          ((isinstance(node.get("phase_id"), str) and
                            not any(isinstance(node.get(key), dict) and isinstance(node[key].get("process"), dict)
                                    and node[key]["process"].get("status") == "exited"
                                    and (node[key].get("operation") == node.get("phase_id") or
                                         (key == "observation" and "operation" not in node[key]))
                                    for key in ("observation", "dependency_observation")))
                           or node.get("reason") == "Supervisor control operation is in progress")):
                        add_active("controller", node.get("phase_id"), reason=node.get("reason"))
                    nested = node.get("last_result")
                    if not isinstance(nested, dict):
                        nested = node.get("controller_observation")
                    node, depth = nested, depth + 1
        unconfirmed = unconfirmed or bool(active_operations)
        observation = detail.get("observation")
        operation_status = observation.get("status") if isinstance(observation, dict) else detail.get("phase_status")
        operation = detail.get("phase_id")
        dependency = detail.get("dependency_observation")
        if isinstance(dependency, dict) and dependency.get("status") in {"running", "uncertain"}:
            operation, operation_status = dependency.get("operation"), dependency["status"]
        stage = detail.get("stage")
        if stage is None and detail is result and result.get("bootstrap_dir") and not result.get("contract_path"):
            stage = "bootstrap"
        operation_source = ("bootstrap" if stage == "bootstrap" or
                            (detail is result and isinstance(result.get("bootstrap_response"), dict)
                             and isinstance(result.get("controller_observation"), dict)
                             and result["controller_observation"].get("status") == "not-started") else "controller")
        evidence = {key: detail[key] for key in evidence_keys if key in detail}
        for key in wrapper_evidence_keys:
            if key not in evidence:
                for layer in reversed(layers):
                    if key in layer:
                        evidence[key] = layer[key]
                        break
        if len(unresolved_lists) > 1:
            evidence["unresolved_operations"] = unresolved
        current["diagnosis"] = {"schema_version": 1, "stage": stage, "repo": detail.get("repo"),
                                "slice_id": detail.get("slice_id"), "lifecycle_status": detail.get("lifecycle_status"),
                                "operation": operation, "operation_source": operation_source,
                                "context_layer": context_layer, "operation_reason": detail.get("reason"),
                                "operation_status": operation_status, "observation": observation,
                                "deadline_at": deadlines[0] if deadlines else None, "deadline_observations": deadlines,
                                "reason": current["reason"],
                                "evidence": evidence, "budgets": budgets,
                                "next_action": "observe" if current["status"] in {"running", "stopping"} or unconfirmed else "inspect-evidence"}
        if deadline_audit_error:
            current["diagnosis"]["deadline_audit_error"] = deadline_audit_error
        if controller_reason is not None:
            current["diagnosis"]["controller_reason"] = controller_reason
        if last_result_reason is not None:
            current["diagnosis"]["last_result_reason"] = last_result_reason
        if len(contexts) > 1:
            current["diagnosis"]["recorded_contexts"] = contexts
        if active_operations:
            current["diagnosis"]["active_operations"] = active_operations
        if uncertain_operations:
            current["diagnosis"]["uncertain_operations"] = uncertain_operations
        parsed_deadlines = []
        for deadline in deadlines:
            try:
                parsed = datetime.fromisoformat(deadline.replace("Z", "+00:00"))
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise ValueError("Deadline needs a timezone")
                parsed_deadlines.append((parsed, deadline))
            except (AttributeError, TypeError, ValueError, OverflowError):
                current["diagnosis"]["deadline_error"] = "Invalid recorded deadline"
        if parsed_deadlines:
            earliest, earliest_text = min(parsed_deadlines, key=lambda item: item[0])
            current["diagnosis"]["deadline_at"] = earliest_text
            current["diagnosis"]["earliest_deadline_at"] = earliest_text
            current["diagnosis"]["deadline_expired"] = earliest <= datetime.now(timezone.utc)
        diagnosed = current
    else:
        diagnosed = diagnosis.attach(current)
    if conflict_reason:
        diagnosed["diagnosis"]["bootstrap_reason"] = conflict_reason
    if recorded_reason is not None:
        diagnosed["diagnosis"]["recorded_reason"] = recorded_reason
    diagnosed["diagnosis"]["budget_error"] = current["reason"]
    if diagnosed["diagnosis"]["next_action"] not in {"observe", "none"}:
        diagnosed["diagnosis"]["next_action"] = "inspect-evidence"
    return diagnosed


def diagnose_completion(supervisor, contract, current, *, expected_contract_sha256=None, inherited_policy=()):
    """Revalidate completion without discarding the controller's operation observations."""
    checked = None
    try:
        value = supervisor.workflow.contract(str(contract), inherited_policy=inherited_policy,
                                             expected_sha256=expected_contract_sha256)
        checked = supervisor.schedule.completion_status(contract, value, inherited_policy=inherited_policy,
                                                         expected_contract_sha256=expected_contract_sha256)
        combined = ({**current, **checked} if checked.get("status") == "completed" else
                    {**checked, "last_result": current, "completion_revalidation": True})
        source = Path(__file__).absolute().parent.parent / "lib" / "status_diagnosis.py"
        supervisor.runtime.guard(contract, [source], inherited_policy=inherited_policy,
                                 expected_sha256=expected_contract_sha256)
        binding = (supervisor.runtime.state.controller_binding.scope(contract, inherited_policy, expected_contract_sha256)
                   if inherited_policy or expected_contract_sha256 is not None else nullcontext())
        with binding:
            diagnosis = supervisor.load("status_diagnosis")
            return diagnosis.attach_budget(combined, str(contract), supervisor.workflow, supervisor.journal,
                                           supervisor.runtime)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, ImportError, SyntaxError) as error:
        if isinstance(checked, dict):
            base = ({**checked, "last_result": current} if checked.get("status") == "completed" else
                    {**checked, "last_result": current, "completion_revalidation": True})
            base["completion_observation"] = checked
        else:
            base = {"status": "uncertain", "last_result": current}
        projected = unverified(base, error)
        projected["diagnosis_error"] = str(error)
        if isinstance(checked, dict) and checked.get("status") != "completed" and checked.get("reason"):
            projected["reason"] = checked["reason"]
        return projected


def start_or_join(supervisor, project, contract, host, executable, *, previous=None, expected_contract_sha256=None,
                  inherited_policy=(), expected_config_sha256=None):
    for attempt in range(2):
        try:
            binding = ({"expected_contract_sha256": expected_contract_sha256}
                       if expected_contract_sha256 is not None else {})
            if inherited_policy:
                binding["inherited_policy"] = inherited_policy
            if expected_config_sha256 is not None:
                binding["expected_config_sha256"] = expected_config_sha256
            result = supervisor.start(project, str(contract), host, executable, expected_status=previous, **binding)
            if result.get("status") == "completed":
                return diagnose_completion(supervisor, contract, result, inherited_policy=inherited_policy,
                                           expected_contract_sha256=expected_contract_sha256)
            return result
        except TimeoutError as error:
            if str(error) != "Supervisor request lock is busy":
                raise
            return {"status": "uncertain", "reason": "Supervisor control operation is in progress"}
        except ValueError as error:
            if str(error) != "Supervisor is already running":
                raise
            current = controller_status_or_uncertain(supervisor, contract, expected_contract_sha256=expected_contract_sha256,
                                                     inherited_policy=inherited_policy)
            if current.get("status") == "completed":
                if previous is None or current == previous:
                    return {"status": "uncertain", "reason": "Concurrent controller request has no new observable result",
                            "last_result": current}
                return diagnose_completion(supervisor, contract, current, inherited_policy=inherited_policy,
                                           expected_contract_sha256=expected_contract_sha256)
            if current.get("status") in {"running", "stopping", "uncertain"}:
                return current
            if current.get("status") != "not-started":
                if previous is not None and current != previous:
                    return current
                return {"status": "uncertain", "reason": "Concurrent controller request has no new observable result",
                        "last_result": current}
            if attempt:
                return {"status": "uncertain", "reason": "Concurrent controller request needs reconciliation",
                        "last_result": current}


def controller_status_or_uncertain(supervisor, contract, *, expected_contract_sha256=None, inherited_policy=()):
    try:
        if inherited_policy:
            supervisor.runtime.guard(contract, [], inherited_policy=inherited_policy)
        if expected_contract_sha256 is not None and supervisor.journal.file_sha256(contract) != expected_contract_sha256:
            raise ValueError("Bootstrap target contract changed before controller observation")
        result = (supervisor.status(contract, inherited_policy=inherited_policy) if inherited_policy
                  else supervisor.status(contract))
        if expected_contract_sha256 is not None and supervisor.journal.file_sha256(contract) != expected_contract_sha256:
            raise ValueError("Bootstrap target contract changed during controller observation")
        return result
    except TimeoutError as error:
        if str(error) != "Supervisor request lock is busy":
            raise
        return {"status": "uncertain", "reason": "Supervisor control operation is in progress"}


def resume(supervisor, contract, *, expected_contract_sha256=None, inherited_policy=()):
    state = controller_status_or_uncertain(supervisor, contract, expected_contract_sha256=expected_contract_sha256,
                                           inherited_policy=inherited_policy)
    if state.get("status") in {"running", "stopping", "uncertain"}:
        return state
    if state.get("status") == "not-started":
        raise ValueError("No saved controller configuration; start this run first")
    config_path = (supervisor.paths(contract, inherited_policy=inherited_policy) if inherited_policy
                   else supervisor.paths(contract)) / "supervisor-config.json"
    if inherited_policy:
        supervisor.runtime.guard(contract, [config_path], inherited_policy=inherited_policy)
    else:
        supervisor.runtime.guard(contract, [config_path])
    config, _ = supervisor.journal.read(config_path)
    if (not isinstance(config, dict) or config.get("contract_path") != str(contract)
            or not isinstance(config.get("project_root"), str) or not isinstance(config.get("executable"), str)
            or config.get("host") not in {"codex", "claude"}):
        raise ValueError("Saved supervisor configuration is invalid")
    return start_or_join(supervisor, config["project_root"], contract, config["host"], config["executable"],
                         previous=state, expected_contract_sha256=expected_contract_sha256, inherited_policy=inherited_policy)


def bound_controller_selection(contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text):
    """Guard helper imports and validate the host's independently retained selection."""
    contract = Path(contract_text)
    if not contract.is_absolute() or ".." in contract.parts or contract.name != "contract.json":
        raise ValueError("An absolute caller-selected contract.json path is required")
    for digest in (contract_sha256, config_sha256):
        if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("Original controller and contract hashes must be SHA-256 values")
    repositories, read_policy = json.loads(repositories_text), json.loads(read_policy_text)
    guard_initial_imports(repositories, read_policy)
    bootstrap = bootstrap_module()
    policy_input = {"repo_paths": {item["id"]: item["path"] for item in repositories},
                    "read_excludes": read_policy["read_excludes"]}
    if read_policy["inherited_read_policy"] is not None:
        policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
    policies = bootstrap.state.read_policy_input(policy_input)
    guarded = bootstrap.state.guard_excluded_paths(contract, policies, pinned=bool(policies))
    if not policies:
        guarded = guarded.resolve()
    if guarded != contract:
        raise ValueError("Caller-selected contract path cannot be retargeted")
    with bootstrap.state.capture_open(guarded) as handle:
        content = handle.read()
    if hashlib.sha256(content).hexdigest() != contract_sha256:
        raise ValueError("Caller-selected contract changed")
    policies = (*policies, *bootstrap.state.read_policy_input(json.loads(content)))
    bootstrap.state.guard_excluded_paths(contract, policies, pinned=bool(policies))
    bootstrap.guard_helper_imports(policies)
    supervisor = supervisor_module()
    return bootstrap, supervisor, contract, policies, guarded


def bound_status(contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text):
    """Observe using only the host's independently retained selection and read policy."""
    bootstrap, supervisor, contract, policies, guarded = bound_controller_selection(
        contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text)
    with bootstrap.state.controller_binding.scope(contract, policies, contract_sha256):
        current = supervisor.status(contract, inherited_policy=policies, expected_config_sha256=config_sha256)
        if current.get("status") == "completed":
            result = diagnose_completion(supervisor, contract, current, inherited_policy=policies,
                                         expected_contract_sha256=contract_sha256)
        else:
            result = supervisor.load("status_diagnosis").attach_budget(current, contract, supervisor.workflow,
                                                                       supervisor.journal, supervisor.runtime)
        with bootstrap.state.capture_open(guarded) as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != contract_sha256:
                raise ValueError("Caller-selected contract changed during observation")
        result = supported_stopped_attribution_action(supported_bound_actions(result), current, supervisor, contract, policies)
        result = supported_author_observation_action(result, current, supervisor, contract)
        result = supported_reviewer_observation_action(result, current, supervisor, contract)
        return supported_operation_observation_action(result, current, supervisor, contract)


def supported_agent_observation_action(result, current, supervisor, contract, *, reviewer):
    """Offer bound resume only for the selected operation or confirmed handoff."""
    controller = current.get("controller_observation", current)
    if not isinstance(controller, dict):
        return result
    saved = selected_controller_status(controller)
    previous = (supervisor.reviewer_observation_request if reviewer else supervisor.author_observation_request)(saved)
    diagnostic = result.get("diagnosis")
    handoff = (supervisor.reviewer_handoff_request if reviewer else supervisor.author_handoff_request)(controller)
    if (isinstance(handoff, dict) and controller.get("status") in {"stopped", "interrupted"}
            and isinstance(diagnostic, dict) and not result.get("unresolved_operations")
            and not any(diagnostic.get(key) for key in ("active_operations", "uncertain_operations", "budget_error",
                "inspected_live_operations", "operation_error", "operation_binding_error", "deadline_expired",
                "deadline_error", "deadline_audit_error"))):
        try:
            deadline = supervisor.journal.autonomous_deadline(str(contract))
            value = supervisor.workflow.contract(str(contract))
            if deadline is not None and supervisor.journal.parse_deadline(handoff["deadline_at"]) == deadline:
                (supervisor.verify_reviewer_handoff if reviewer else supervisor.verify_author_handoff)(contract, value, handoff)
                diagnostic["next_action"] = "resume"
                diagnostic["next_action_reason"] = "Resume after the confirmed " + ("reviewer" if reviewer else "author") + " handoff"
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return result
    if (not isinstance(previous, dict) or not isinstance(diagnostic, dict) or result.get("unresolved_operations")
            or controller.get("reason") != "A recorded worker observation requires reconciliation before controller restart"
            or any(diagnostic.get(key) for key in ("budget_error", "deadline_expired", "deadline_error", "deadline_audit_error",
                "operation_error", "operation_binding_error"))):
        return result
    operations = diagnostic.get("active_operations", []) + diagnostic.get("uncertain_operations", [])
    def selected(item):
        if not isinstance(item, dict):
            return False
        if any(key in item for key in ("controller_layer", "bootstrap_operation", "controller_contract",
                                       "controller_contract_sha256")):
            return False
        if item.get("operation") == previous["phase_id"]:
            scope = item.get("scope")
            return (item.get("kind") in {"phase", "observation"} and isinstance(scope, dict)
                    and scope.get("stage") == ("review" if reviewer else "implementation") and scope.get("repo") == previous["repo"]
                    and scope.get("phase_id") == previous["phase_id"])
        return (item.get("layer") == 0 and item.get("kind") == "observation" and item.get("operation") is None
                and item.get("observation") == controller.get("observation")
                and controller.get("observation") == {"status": "unavailable", "possibly_live": True})
    if not all(selected(item) for item in operations):
        return result
    inspected = diagnostic.get("inspected_live_operations", [])
    if (not isinstance(inspected, list) or any(not isinstance(item, dict) or item.get("operation") != previous["phase_id"]
            or any(key in item for key in ("controller_layer", "bootstrap_operation", "controller_contract",
                                           "controller_contract_sha256")) for item in inspected)):
        return result
    try:
        deadline = supervisor.journal.autonomous_deadline(str(contract))
        if deadline is not None and supervisor.journal.parse_deadline(previous["deadline_at"]) == deadline:
            diagnostic["next_action"] = "resume"
            diagnostic["next_action_reason"] = "Resume observation of the original " + ("reviewer" if reviewer else "author") + " operation"
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return result


def supported_reviewer_observation_action(result, current, supervisor, contract):
    return supported_agent_observation_action(result, current, supervisor, contract, reviewer=True)


def supported_author_observation_action(result, current, supervisor, contract):
    return supported_agent_observation_action(result, current, supervisor, contract, reviewer=False)


def supported_operation_observation_action(result, current, supervisor, contract):
    """Offer resume only after reobserving the selected operation."""
    controller = current.get("controller_observation", current)
    if not isinstance(controller, dict):
        return result
    saved = selected_controller_status(controller)
    previous = supervisor.operation_observation_request(saved)
    diagnostic = result.get("diagnosis")
    if (not isinstance(previous, dict) or not isinstance(diagnostic, dict) or result.get("unresolved_operations")
            or any(diagnostic.get(key) for key in ("deadline_expired", "deadline_error",
                   "deadline_audit_error", "operation_error", "operation_binding_error"))):
        return result
    operations = diagnostic.get("active_operations", []) + diagnostic.get("uncertain_operations", [])
    for item in operations:
        if not isinstance(item, dict) or any(key in item for key in ("controller_layer", "bootstrap_operation",
                                                                      "controller_contract", "controller_contract_sha256")):
            return result
        if item.get("operation") == previous["phase_id"]:
            scope = item.get("scope")
            if isinstance(scope, dict) and any(scope.get(key) is not None and scope[key] != previous.get(key)
                                               for key in ("stage", "repo", "slice_id", "phase_id")):
                return result
            continue
        if not (item.get("layer") == 0 and item.get("kind") == "observation" and item.get("operation") is None
                and item.get("observation") == controller.get("observation")
                and controller.get("observation") == {"status": "unavailable", "possibly_live": True}
                and controller.get("reason") == "A recorded worker observation requires reconciliation before controller restart"):
            return result
    inspected = diagnostic.get("inspected_live_operations", [])
    if (not isinstance(inspected, list) or any(not isinstance(item, dict) or item.get("operation") != previous["phase_id"]
            or any(key in item for key in ("controller_layer", "bootstrap_operation", "controller_contract",
                                           "controller_contract_sha256")) for item in inspected)):
        return result
    try:
        deadline = supervisor.journal.autonomous_deadline(str(contract))
        value = supervisor.workflow.contract(str(contract))
        budget_error = diagnostic.get("budget_error")
        if budget_error:
            initial = (budget_error == "No lifecycle history" and previous["stage"] == "slice-implement"
                       and isinstance(diagnostic.get("budget_state_path"), str)
                       and not supervisor.workflow.history(Path(contract).parent / previous["repo"] / "slices" /
                                                           previous["slice_id"], value))
            if not initial:
                return result
        if deadline is None or supervisor.journal.parse_deadline(previous["deadline_at"]) != deadline:
            return result
        observed = supervisor.observe_recorded_operation(contract, value, previous)
        if observed["status"] in {"running", "finished"}:
            diagnostic["next_action"] = "resume"
            diagnostic["next_action_reason"] = "Resume observation of the original operation"
            if result.get("next_action") == "observe":
                result["next_action"] = "resume"
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return result


def supported_stopped_attribution_action(result, current, supervisor, contract, policies):
    """Recommend only the observation-only resume supported under this binding."""
    saved = selected_controller_status(current)
    previous = supervisor.stopped_attribution_observation(saved)
    diagnostic = result.get("diagnosis")
    operations = ((diagnostic.get("active_operations", []) + diagnostic.get("uncertain_operations", []))
                  if isinstance(diagnostic, dict) else [])
    def selected_operation(item):
        if not isinstance(item, dict):
            return False
        if item.get("operation") == previous.get("phase_id"):
            return True
        return (item.get("layer") == 0 and item.get("kind") == "observation"
                and item.get("operation") is None and item.get("observation") == current.get("observation")
                and current.get("reason") == "Attribution resume requires the original controller policy binding"
                and current.get("observation") == {"status": "unavailable", "possibly_live": True})
    if (previous is not None and not policies and isinstance(diagnostic, dict)
            and not result.get("unresolved_operations")
            and all(selected_operation(item) for item in operations)
            and not any(diagnostic.get(key) for key in ("budget_error", "deadline_expired", "deadline_error", "deadline_audit_error"))
            and (current.get("reason") == "Attribution resume requires the original controller policy binding"
                 or (current.get("reason") == "Stop requested before controller dispatch"
                     and isinstance(current.get("launch_observation"), dict)
                     and current["launch_observation"].get("status") == "cancelled"))):
        try:
            deadline = supervisor.journal.autonomous_deadline(str(contract))
            if deadline is not None and supervisor.journal.parse_deadline(previous["deadline_at"]) == deadline:
                diagnostic["next_action"] = "resume"
                diagnostic["next_action_reason"] = "Resume observation of the original attribution operation"
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return result


def selected_controller_status(current):
    """Unwrap only supervisor projections that explicitly retain the saved status."""
    if (current.get("status") == "uncertain"
            or (current.get("status") == "stopped"
                and current.get("reason") == "Stop requested before controller dispatch"
                and isinstance(current.get("launch_observation"), dict)
                and current["launch_observation"].get("status") == "cancelled")):
        return current.get("last_result")
    return current


def supported_bound_actions(result):
    """Do not recommend a bound controller action that the CLI cannot perform."""
    diagnostic = result.get("diagnosis")
    launch = result.get("launch_observation")
    if (isinstance(diagnostic, dict) and diagnostic.get("next_action") == "resume"
            and result.get("status") in {"stopped", "interrupted"} and result.get("last_result") is None
            and isinstance(launch, dict) and launch.get("status") in {"cancelled", "failed"}):
        return result
    if isinstance(diagnostic, dict) and diagnostic.get("stage") == "preflight":
        evidence = diagnostic.get("evidence", {})
        observation = evidence.get("observation", {})
        budget = diagnostic.get("budgets", {}).get("preflight_recovery_retries", {})
        controller = result.get("controller_observation", result)
        if (result.get("status") == "blocked" and isinstance(controller, dict) and controller.get("status") == "blocked"
                and isinstance(observation, dict) and observation.get("status") == "finished"
                and isinstance(budget, dict) and type(budget.get("remaining")) is int and budget["remaining"] > 0
                and not evidence.get("preflight_recovery_path") and diagnostic.get("next_action") == "inspect-evidence"
                and not any(diagnostic.get(key) for key in ("active_operations", "uncertain_operations", "budget_error",
                    "deadline_expired", "deadline_error", "deadline_audit_error"))):
            diagnostic["next_action"] = "recover-preflight"
            return result
    if (isinstance(diagnostic, dict) and result.get("status") == "blocked" and diagnostic.get("stage") == "preflight"
            and diagnostic.get("evidence", {}).get("preflight_recovery_path")
            and diagnostic.get("next_action") == "inspect-evidence"
            and not any(diagnostic.get(key) for key in ("active_operations", "uncertain_operations", "budget_error",
                "deadline_expired", "deadline_error", "deadline_audit_error"))):
        diagnostic["next_action"] = "resume"
        return result
    if (isinstance(diagnostic, dict) and diagnostic.get("next_action") == "resume"
            and result.get("status") == "blocked" and diagnostic.get("stage") in {"pre-review", "gates", "scenario-before", "scenario-after"}
            and diagnostic.get("evidence", {}).get("recovery_result", {}).get("status") == "available"):
        return result
    if (isinstance(diagnostic, dict) and diagnostic.get("next_action") == "resume"
            and result.get("status") == "blocked" and diagnostic.get("stage") in {"review", "implementation"}
            and diagnostic.get("evidence", {}).get("verified_retirement")
            and diagnostic.get("evidence", {}).get("recovery_result", {}).get("status") == "available"):
        return result
    if isinstance(diagnostic, dict) and diagnostic.get("next_action") == "resume":
        diagnostic["next_action"] = "inspect-evidence"
        diagnostic["next_action_reason"] = "Bound controller resume is not yet available"
    return result


def bound_recover_preflight(contract_text, repo, reason, contract_sha256, config_sha256, repositories_text, read_policy_text):
    bootstrap, supervisor, contract, policies, guarded = bound_controller_selection(
        contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text)
    with bootstrap.state.controller_binding.scope(contract, policies, contract_sha256):
        result = supervisor.bound_preflight_recovery(Path.cwd().resolve(), contract, repo, reason,
            inherited_policy=policies, expected_contract_sha256=contract_sha256, expected_config_sha256=config_sha256)
        try:
            with bootstrap.state.capture_open(guarded) as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != contract_sha256:
                    raise ValueError("Caller-selected contract changed")
        except (OSError, ValueError, TypeError):
            return {"status": "uncertain", "reason": "Recovery publication may exist; contract changed during observation",
                    "reconciliation_required": True, "next_action": "observe", "recovery_observation": result}
        return result


def bound_recover(contract_text, blocker, reason, contract_sha256, config_sha256, repositories_text, read_policy_text):
    bootstrap, supervisor, contract, policies, guarded = bound_controller_selection(
        contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text)
    with bootstrap.state.controller_binding.scope(contract, policies, contract_sha256):
        result = supervisor.bound_dependency_recovery(Path.cwd().resolve(), contract, blocker, reason,
            inherited_policy=policies, expected_contract_sha256=contract_sha256, expected_config_sha256=config_sha256)
        try:
            with bootstrap.state.capture_open(guarded) as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != contract_sha256:
                    raise ValueError("Caller-selected contract changed")
        except (OSError, ValueError, TypeError):
            return {"status": "uncertain", "reason": "Recovery publication or probe may exist; contract changed during observation",
                    "reconciliation_required": True, "next_action": "observe", "recovery_observation": result}
        return result


def bound_resume(contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text):
    """Resume a recorded correction or stopped observation under the original selection."""
    bootstrap, supervisor, contract, policies, guarded = bound_controller_selection(
        contract_text, contract_sha256, config_sha256, repositories_text, read_policy_text)
    with bootstrap.state.controller_binding.scope(contract, policies, contract_sha256):
        current = supervisor.status(contract, inherited_policy=policies, expected_config_sha256=config_sha256)
        if current.get("status") in {"running", "stopping"}:
            return current
        if current.get("status") == "completed":
            return diagnose_completion(supervisor, contract, current, inherited_policy=policies,
                                       expected_contract_sha256=contract_sha256)
        unstarted = (current.get("status") in {"interrupted", "stopped"} and current.get("last_result") is None
                     and current.get("launch_observation", {}).get("status") in {"cancelled", "failed"})
        saved = selected_controller_status(current)
        if current.get("status") == "interrupted" and isinstance(supervisor.author_handoff_request(current), dict):
            saved = current["last_result"]
        if current.get("status") == "interrupted" and isinstance(supervisor.reviewer_handoff_request(current), dict):
            saved = current["last_result"]
        if current.get("status") == "interrupted" and isinstance(supervisor.operation_observation_request(current), dict):
            saved = current["last_result"]
        attribution_resume = supervisor.stopped_attribution_observation(saved) is not None
        author_resume = isinstance(supervisor.author_observation_request(saved), dict)
        handoff_resume = isinstance(supervisor.author_handoff_request(saved), dict)
        reviewer_resume = isinstance(supervisor.reviewer_observation_request(saved), dict)
        review_handoff_resume = isinstance(supervisor.reviewer_handoff_request(saved), dict)
        operation_resume = isinstance(supervisor.operation_observation_request(saved), dict)
        host_resume = (isinstance(saved, dict) and saved.get("stage") in {"review", "implementation"}
                       and saved.get("failure") == "pre-intent" and isinstance(saved.get("blocker"), str))
        scenario_resume = (isinstance(saved, dict) and saved.get("stage") in {"scenario-before", "scenario-after"}
                           and saved.get("reason") == "Declared scenario dependency is unavailable"
                           and isinstance(saved.get("blocker"), str))
        if not unstarted and not attribution_resume and not author_resume and not handoff_resume and not reviewer_resume and not review_handoff_resume and not operation_resume and (not isinstance(saved, dict) or saved.get("status") != "blocked"
                or (saved.get("stage") not in {"preflight", "pre-review", "gates"} and not host_resume and not scenario_resume)):
            return current
        if unstarted:
            saved = None
        else:
            observed = saved
            status_path = supervisor.paths(contract, inherited_policy=policies, expected_sha256=contract_sha256) / "supervisor-status.json"
            supervisor.runtime.guard(contract, [status_path], inherited_policy=policies, expected_sha256=contract_sha256)
            saved, _ = supervisor.journal.read(status_path)
            if (not isinstance(saved, dict) or ((attribution_resume or host_resume or author_resume or handoff_resume or reviewer_resume or review_handoff_resume or operation_resume) and saved != observed)
                    or any(saved.get(key) != observed.get(key) for key in ("status", "stage", "repo", "phase_id"))):
                raise ValueError("Controller status changed after observation")
        config_path = supervisor.paths(contract, inherited_policy=policies, expected_sha256=contract_sha256) / "supervisor-config.json"
        supervisor.runtime.guard(contract, [config_path], inherited_policy=policies, expected_sha256=contract_sha256)
        config, actual_sha = supervisor.journal.read(config_path)
        if (actual_sha != config_sha256 or not isinstance(config, dict) or config.get("contract_path") != str(contract)
                or not isinstance(config.get("project_root"), str) or not isinstance(config.get("executable"), str)
                or config.get("host") not in {"codex", "claude"}):
            raise ValueError("Supervisor configuration differs from the original selection")
        result = start_or_join(supervisor, config["project_root"], contract, config["host"], config["executable"],
                               previous=saved, expected_contract_sha256=contract_sha256,
                               inherited_policy=policies, expected_config_sha256=config_sha256)
        try:
            with bootstrap.state.capture_open(guarded) as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != contract_sha256:
                    raise ValueError("Caller-selected contract changed")
        except (OSError, ValueError, TypeError):
            return {"status": "uncertain", "reason": "Controller may have started; contract changed during observation",
                    "reconciliation_required": True, "next_action": "observe", "controller_observation": result}
        return result


def main(argv=None, *, prepared_callback=None):
    args = parser().parse_args(argv)
    if args.command == "auto-status":
        repositories, read_policy = json.loads(args.repositories), json.loads(args.read_policy)
        if (args.target_contract is None) != (args.target_sha256 is None):
            raise ValueError("The caller-selected contract path and hash must be supplied together")
        if args.controller_config_sha256 is not None and args.target_contract is None:
            raise ValueError("A controller configuration hash requires the caller-selected contract path and hash")
        guard_initial_imports(repositories, read_policy)
        bootstrap = bootstrap_module()
        target = ((args.target_contract, args.target_sha256) if args.target_contract is not None else None)
        target_options = {"expected_target": target} if target is not None else {}
        if args.controller_config_sha256 is not None:
            target_options["expected_config_sha256"] = args.controller_config_sha256
        result = bootstrap.status(Path.cwd().resolve(), args.bootstrap_dir, repositories, read_policy, **target_options)
        diagnosis = None
        contract = result.get("contract_path")
        try:
            if result.get("controller_observation_error"):
                return unverified(result, result["controller_observation_error"], diagnosis)
            if target is not None and contract is not None:
                receipt = result.get("bootstrap_target_receipt")
                if (contract != target[0] or result.get("controller_contract_sha256") != target[1]
                        or not isinstance(receipt, dict) or receipt.get("event") != "bootstrap-target"
                        or receipt.get("contract_path") != target[0] or receipt.get("contract_sha256") != target[1]):
                    raise ValueError("Bootstrap observation differs from the caller-selected contract")
            policy_input = {"repo_paths": {item["id"]: item["path"] for item in repositories},
                            "read_excludes": read_policy["read_excludes"]}
            if read_policy["inherited_read_policy"] is not None:
                policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
            policies = bootstrap.state.read_policy_input(policy_input)
            if contract is not None:
                selected = Path(contract)
                if not selected.is_absolute() or ".." in selected.parts or selected.name != "contract.json":
                    raise ValueError("Invalid controller contract in bootstrap status")
                expected_sha = result.get("controller_contract_sha256")
                if (not isinstance(expected_sha, str) or len(expected_sha) != 64
                        or any(char not in "0123456789abcdef" for char in expected_sha)):
                    raise ValueError("Controller observation has no bound contract hash")
                guarded = bootstrap.state.guard_excluded_paths(selected, policies, pinned=bool(policies))
                if not policies:
                    guarded = guarded.resolve()
                with bootstrap.state.capture_open(guarded) as handle:
                    content = handle.read()
                selected_sha = hashlib.sha256(content).hexdigest()
                if selected_sha != expected_sha:
                    raise ValueError("Controller contract changed before diagnosis")
                receipt = result.get("bootstrap_target_receipt")
                if receipt is not None and (not isinstance(receipt, dict) or receipt.get("contract_sha256") != selected_sha):
                    raise ValueError("Bootstrap target contract changed before diagnosis")
                policies = (*policies, *bootstrap.state.read_policy_input(json.loads(content)))
            bootstrap.guard_helper_imports(policies)
            try:
                supervisor = supervisor_module()
                diagnosis = supervisor.load("status_diagnosis")
            except (ImportError, SyntaxError) as error:
                raise ValueError("Cannot load controller diagnosis helpers: " + str(error)) from error
            if contract is None:
                return diagnosis.attach_budget(result, None, supervisor.workflow, supervisor.journal, supervisor.runtime)
            with bootstrap.state.controller_binding.scope(selected, policies, selected_sha):
                diagnosed = diagnosis.attach_budget(result, str(selected), supervisor.workflow, supervisor.journal,
                                                     supervisor.runtime)
                with bootstrap.state.capture_open(guarded) as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != expected_sha:
                        raise ValueError("Controller contract changed during diagnosis")
                if (result.get("status") == "completed" and
                        (diagnosed["diagnosis"].get("budget_error") or diagnosed["diagnosis"].get("deadline_audit_error"))):
                    raise ValueError("Completed controller diagnosis could not be verified")
                if args.controller_config_sha256 is not None:
                    diagnosed = supported_bound_actions(diagnosed)
                    diagnosed = supported_stopped_attribution_action(diagnosed, result, supervisor, selected, policies)
                    diagnosed = supported_author_observation_action(diagnosed, result, supervisor, selected)
                    diagnosed = supported_reviewer_observation_action(diagnosed, result, supervisor, selected)
                    diagnosed = supported_operation_observation_action(diagnosed, result, supervisor, selected)
                return diagnosed
        except (OSError, ValueError, TypeError, KeyError) as error:
            return unverified(result, error, diagnosis)
    if args.command in {"proposal-context", "propose"}:
        module = context_module()
        context = module.build(Path.cwd().resolve(), args.workflow, args.request,
                               json.loads(args.repositories), json.loads(args.read_policy), plan_path=args.plan_path)
        if args.command == "propose":
            return planner_module().advance(Path.cwd().resolve(), context, args.host, args.executable)
        return {"prompt": module.planner_prompt(context)} if args.format == "prompt" else context
    if args.command in {"prepare", "launch", "auto-step", "auto"}:
        def absolute_path(text):
            path = Path(text)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError("Preparation paths must be absolute")
            return path
        project = Path.cwd().resolve()
        plan = str(absolute_path(args.plan_path)) if args.plan_path else None
        repositories = json.loads(args.repositories)
        read_policy = json.loads(args.read_policy)
        preparation = preparation_module()
        if args.command in {"launch", "auto-step", "auto"}:
            executable = Path(args.executable)
            if not executable.is_absolute() or ".." in executable.parts:
                raise ValueError("An absolute host executable path is required")
        if args.command == "auto":
            return bootstrap_module().advance(project, args.workflow, absolute_path(args.run_dir), args.request,
                args.authorization, args.approved_at, repositories, read_policy, args.host, str(executable),
                plan_path=plan)
        if args.command == "auto-step":
            run = absolute_path(args.run_dir)
            if run.parent != project / "plans" / ("." + args.workflow + "-runs"):
                raise ValueError("Run must be directly under the selected project workflow directory")
            if not args.request.strip() or not args.authorization.strip():
                raise ValueError("Original request and explicit autonomy authorization are required")
            approved = datetime.fromisoformat(args.approved_at.replace("Z", "+00:00"))
            if approved.tzinfo is None or approved.utcoffset() is None or approved > datetime.now(timezone.utc):
                raise ValueError("Autonomy authorization time must be known and not in the future")
            context = context_module().build(project, args.workflow, args.request, repositories, read_policy, plan_path=plan)
            feedback = json.loads(args.proposal_feedback) if args.proposal_feedback is not None else None
            proposal = planner_module().advance(project, context, args.host, str(executable),
                                                revision=args.proposal_revision, feedback=feedback,
                                                technical_limit=args.proposal_retry_limit, deadline=args.proposal_deadline)
            if proposal["status"] != "proposed":
                return {**proposal, "stage": "proposal"}
            proposal_path = absolute_path(proposal["proposal_path"])
        else:
            proposal_path = absolute_path(args.proposal)
        preserved_proposal = None
        try:
            if args.command == "auto-step" and feedback is not None:
                previous = feedback.get("previous_proposal", {})
                required = previous.get("slicing_required", []) if isinstance(previous, dict) else []
                current = proposal["proposal"].get("slicing_required", [])
                if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
                    raise ValueError("Invalid prior required slicing in planner feedback")
                if not set(required) <= set(current):
                    preserved_proposal = previous
                    raise preparation.InvalidProposal("A planner revision cannot remove explicitly required slicing")
            prepared = preparation.prepare(project, absolute_path(args.run_dir), args.workflow, args.request,
                args.authorization, args.approved_at, repositories, read_policy,
                proposal_path, plan_path=plan,
                new_run_check=(lambda: preparation.require_host_executable(str(executable), repositories, read_policy))
                if args.command in {"launch", "auto-step"} else None,
                require_automatable_checks=args.command == "auto-step",
                deadline_at=args.proposal_deadline if args.command == "auto-step" else None,
                slicer_resolver=(lambda candidate: preparation.load("autonomous_slicer_candidate").resolve(
                    project, run, context, candidate, args.host, str(executable),
                    technical_limit=args.proposal_retry_limit, deadline=args.proposal_deadline,
                    revision=args.proposal_revision, feedback=feedback))
                    if args.command == "auto-step" else None)
        except preparation.InvalidProposal as error:
            if args.command != "auto-step":
                raise
            state = preparation.state
            policy_input = {"repo_paths": {item["id"]: item["path"] for item in repositories},
                            "read_excludes": read_policy["read_excludes"]}
            if read_policy["inherited_read_policy"] is not None:
                policy_input["inherited_read_policy"] = read_policy["inherited_read_policy"]
            policies = state.read_policy_input(policy_input)
            if state.guarded_exists(absolute_path(args.run_dir), policies):
                raise
            record = {"schema_version": 1, "revision": args.proposal_revision, "reason": str(error),
                      "proposal_sha256": state.digest(proposal["proposal"]), "run_dir": str(run)}
            record_path = Path(proposal["operation_dir"]) / "contract-validation.json"
            journal = planner_module().journal
            try:
                journal.publish(record_path, record)
            except FileExistsError:
                existing, _ = journal.read(record_path)
                if existing != record:
                    raise ValueError("Recorded proposal validation differs from the original")
            return {"status": "revise", "stage": "proposal", "reason": str(error),
                    "previous_proposal": preserved_proposal if preserved_proposal is not None else proposal["proposal"],
                    "validation_path": str(record_path),
                    "revision": args.proposal_revision, "technical_retries_used": proposal["technical_retries_used"]}
        if args.command == "prepare":
            return prepared
        if prepared.get("stage") == "slicer" and prepared.get("status") != "ready":
            return prepared
        contract = contract_path(prepared["contract_path"])
        inherited_policy = ()
        if prepared_callback is not None:
            if args.command != "auto-step":
                raise ValueError("A bootstrap target callback requires auto-step")
            inherited_policy = prepared_callback(prepared) or ()
        supervisor = supervisor_module()
        expected_sha = prepared.get("contract_sha256") if prepared_callback is not None else None
        current = controller_status_or_uncertain(supervisor, contract, expected_contract_sha256=expected_sha,
                                                 inherited_policy=inherited_policy)
        if current.get("status") == "not-started":
            running = start_or_join(supervisor, project, contract, args.host, str(executable), previous=current,
                                    expected_contract_sha256=expected_sha, inherited_policy=inherited_policy)
        else:
            running = resume(supervisor, contract, expected_contract_sha256=expected_sha, inherited_policy=inherited_policy)
        return {**running, "contract_path": str(contract), "preparation_status": prepared["status"]}
    if args.command in {"status", "resume", "recover-preflight", "recover"}:
        selected = (args.contract_sha256, args.controller_config_sha256, args.repositories, args.read_policy)
        if any(value is not None for value in selected):
            if any(value is None for value in selected):
                raise ValueError("Bound controller operation requires the original contract hash, configuration hash, repositories and read policy")
            if args.command == "status":
                return bound_status(args.contract, *selected)
            if args.command == "resume":
                return bound_resume(args.contract, *selected)
            if args.command == "recover-preflight":
                return bound_recover_preflight(args.contract, args.repo, args.reason, *selected)
            return bound_recover(args.contract, args.blocker, args.reason, *selected)
    contract = contract_path(args.contract, reject_symlink=args.command in {"status", "resume", "recover-preflight", "recover"})
    if args.command == "recover":
        return supervisor_module().legacy_dependency_recovery(Path.cwd().resolve(), contract, args.blocker, args.reason)
    if args.command == "recover-preflight":
        return supervisor_module().legacy_preflight_recovery(Path.cwd().resolve(), contract, args.repo, args.reason)
    supervisor = supervisor_module()
    if args.command == "status":
        current = supervisor.status(contract)
        if current.get("status") == "completed":
            return diagnose_completion(supervisor, contract, current)
        return supervisor.load("status_diagnosis").attach_budget(current, contract, supervisor.workflow,
                                                                  supervisor.journal, supervisor.runtime)
    if args.command == "stop":
        return supervisor.stop(contract)
    if args.command == "start":
        executable = Path(args.executable)
        if not executable.is_absolute() or ".." in executable.parts:
            raise ValueError("An absolute host executable path is required")
        return supervisor.start(Path.cwd().resolve(), contract, args.host, str(executable))
    return resume(supervisor, contract)


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=True, sort_keys=True))
    except (ValueError, OSError, KeyError, TypeError) as error:
        print(json.dumps({"status": "error", "reason": str(error)}, ensure_ascii=True, sort_keys=True), file=sys.stderr)
        raise SystemExit(1)
