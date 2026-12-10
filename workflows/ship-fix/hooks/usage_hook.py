"""Store host-provided dispatch bindings without copying task content."""

import fcntl
import hashlib
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import sys


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def marker(value):
    if not isinstance(value, str):
        return None
    matches = re.findall(r"^SHIP_USAGE=(\{[^\n]*\})\s*$", value, re.MULTILINE)
    if len(matches) != 1:
        return None
    try:
        result = json.loads(matches[0])
    except ValueError:
        return None
    if (not isinstance(result, dict) or not {"run_dir", "phase_id"}.issubset(result)
            or set(result) - {"run_dir", "phase_id", "read_policy"}
            or not all(isinstance(result[key], str) for key in ("run_dir", "phase_id"))
            or "read_policy" in result and not isinstance(result["read_policy"], dict)):
        return None
    return result


def policies_for_run(state, run):
    """Load the published contract's read policy."""
    return state.contract_read_policy(run / "contract.json")


def record(payload, host):
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in {"PreToolUse", "PostToolUse"}:
        return False
    if payload.get("agent_id"):
        return False
    names = {"claude": {"Agent", "Task", "SendMessage"},
             "codex": {"Agent", "spawn_agent", "followup_task", "send_input"}}
    tool_name = payload.get("tool_name")
    if host == "codex" and isinstance(tool_name, str):
        tool_name = re.split(r"[.:]|__", tool_name)[-1]
    if tool_name not in names.get(host, set()):
        return False
    args = payload.get("tool_input")
    if not isinstance(args, dict):
        return False
    task = (args.get("prompt") or args.get("content") or args.get("message")
            if host == "claude" else args.get("message"))
    reference = marker(task)
    if not reference:
        return False
    cwd = payload.get("cwd")
    if not isinstance(cwd, str):
        return False
    base = Path(cwd).resolve()
    root = next((p for p in (base, *base.parents)
                 if (p / ".agents/workflows/ship-fix/scripts/ship_state.py").is_file()), None)
    if root is None:
        return False
    run = Path(reference["run_dir"])
    phase_id = reference["phase_id"]
    if (not run.is_absolute() or run.is_symlink() or not re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id)
            or phase_id in {".", ".."} or run.parent.resolve() not in
            {(root / "plans/.ship-runs").resolve(), (root / "plans/.fix-runs").resolve()}):
        return False
    run = run.resolve()
    scripts = root / ".agents/workflows/ship-fix/scripts"
    state = load("usage_hook_state", scripts / "ship_state.py")
    store = load("usage_hook_store", scripts / "ship_usage_store.py")
    bootstrap = state.read_policy_input(reference["read_policy"]) if "read_policy" in reference else ()
    state.guard_excluded_paths(run, bootstrap, scope=True, pinned=bool(bootstrap))
    state.guard_excluded_paths(run / "contract.json", bootstrap, pinned=bool(bootstrap))
    draft_path = state.guard_excluded_paths(run / "slicer-draft.json", bootstrap, pinned=bool(bootstrap))
    if not (run / "contract.json").exists() and draft_path.is_file():
        if "read_policy" not in reference:
            return False
        with state.capture_open(draft_path) as handle:
            draft = json.load(handle)
        if (not isinstance(draft, dict) or draft.get("slicer_draft") is not True
                or bootstrap != state.read_policy_input(draft)):
            raise ValueError("Slicer usage marker has an invalid read policy")
    policy = (*bootstrap, *policies_for_run(state, run))
    state.guard_excluded_paths(run, policy, pinned=bool(policy))
    state.guard_excluded_paths(run / "usage.json", policy, pinned=bool(policy))
    state.guard_excluded_paths(run / "setup-replacement.json", policy, pinned=bool(policy))
    with state.open_directory(run) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        metadata_path = state.guard_excluded_paths(run / "run.json", policy, pinned=bool(policy))
        with state.capture_open(metadata_path) as handle:
            meta = json.load(handle)
        if not isinstance(meta, dict) or meta.get("usage_schema_version") != 1 or meta.get("run_id") != run.name:
            return False
        start_path = state.guard_excluded_paths(run / "telemetry" / (phase_id + "-start.json"), policy, pinned=True)
        with state.capture_open(start_path) as handle:
            start = json.load(handle)
        if (not isinstance(start, dict) or start.get("phase_id") != phase_id or start.get("run_id") != run.name
                or start.get("event") != "phase-start"):
            return False
        session = payload.get("session_id")
        session = session if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session) else None
        if session and start.get("session_id") and start["session_id"] != session:
            return False
        response = payload.get("tool_response")
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except ValueError:
                response = None
        response = response if isinstance(response, dict) else {}
        agent = response.get("agentId") if host == "claude" else response.get("agent_id") or response.get("task_name")
        agent = agent or args.get("target") or args.get("recipient") or args.get("id") or args.get("resume")
        agent = agent if isinstance(agent, str) and agent else None
        tool_id = payload.get("tool_use_id")
        tool_id = tool_id if isinstance(tool_id, str) and tool_id else None
        role = args.get("subagent_type") if host == "claude" else args.get("agent_type")
        role = role if isinstance(role, str) and role in {"implementer", "reviewer", "plan-checker", "slicer"} else None
        if role is None:
            role = {"implement": "implementer", "review-fix": "implementer", "gate-fix": "implementer", "matrix-refresh": "implementer",
                    "review": "reviewer", "checker": "plan-checker", "slicer": "slicer"}.get(start.get("phase"))
        configured_model = store.configured_model(root, scripts, state.guard_excluded_paths, state.capture_open,
                                                  policy, role, host)
        binding = {"kind": "phase_binding", "host": host, "phase_id": phase_id,
                   "session_id": session or start.get("session_id") or None,
                   "agent_id": agent, "tool_use_id": tool_id, "role": role,
                   "turn_id": payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None,
                   "configured_model": configured_model,
                   "requested_model_override": args.get("model") if isinstance(args.get("model"), str) else None,
                   "missing": {key: "Host did not provide this identifier" for key, value in
                               (("session_id", session), ("agent_id", agent), ("tool_use_id", tool_id)) if value is None}}
        if configured_model is None:
            binding["missing"]["configured_model"] = "Role or configured model unavailable at dispatch"
        store.merge_locked(run, run.name, [binding])
        if payload["hook_event_name"] == "PostToolUse":
            state.capture_usage_locked(run, policy)
        return True


def record_stop(payload, host):
    """Capture an open phase only when the host identifies its run session."""
    if not isinstance(payload, dict) or payload.get("hook_event_name") not in {"SubagentStop", "Interrupt"}:
        return 0
    session, cwd = payload.get("session_id"), payload.get("cwd")
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", session) or not isinstance(cwd, str):
        return 0
    base = Path(cwd).resolve()
    root = next((p for p in (base, *base.parents)
                 if (p / ".agents/workflows/ship-fix/scripts/ship_state.py").is_file()), None)
    if root is None:
        return 0
    scripts = root / ".agents/workflows/ship-fix/scripts"
    state = load("usage_stop_state", scripts / "ship_state.py")
    store = load("usage_stop_store", scripts / "ship_usage_store.py")
    agent = payload.get("agent_id")
    if payload["hook_event_name"] == "SubagentStop" and (not isinstance(agent, str) or not agent):
        return 0
    captured = 0
    for namespace in (".ship-runs", ".fix-runs"):
        directory = root / "plans" / namespace
        if not directory.is_dir():
            continue
        for run in directory.iterdir():
            if run.is_symlink() or not run.is_dir():
                continue
            try:
                if not (run / "contract.json").exists() and (run / "slicer-draft.json").exists():
                    continue
                policies = policies_for_run(state, run)
                state.guard_excluded_paths(run, policies, scope=True, pinned=bool(policies))
                with state.open_directory(run) as fd:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    meta = store.read_at(fd, "run.json")
                    artifact = store.read_at(fd, "usage.json")
                    if (not isinstance(meta, dict) or meta.get("usage_schema_version") != 1
                            or not isinstance(artifact, dict) or artifact.get("run_id") != run.name
                            or artifact.get("schema_version") != 1 or not isinstance(artifact.get("observations"), dict)):
                        continue
                    bindings = []
                    sessions = set()
                    session_events = []
                    for digest, item in artifact["observations"].items():
                        if not isinstance(item, dict) or hashlib.sha256(store.canonical(item)).hexdigest() != digest:
                            raise ValueError("Invalid usage observation")
                        if item.get("kind") == "phase_binding" and item.get("session_id") == session and item.get("host") == host:
                            bindings.append(item)
                        if item.get("kind") == "session" and item.get("session_id"):
                            sessions.add(item["session_id"])
                            if item["session_id"] == session and item.get("host") in {host, "unknown", None}:
                                session_events.append(item)
                    session_events.sort(key=lambda item: item.get("at") or "")
                    active_session = bool(session_events and session_events[-1].get("event") == "enter")
                    if payload["hook_event_name"] == "SubagentStop":
                        candidates = [item for item in bindings if item.get("agent_id") == agent]
                        if not candidates and host == "claude":
                            transcript = payload.get("agent_transcript_path")
                            if isinstance(transcript, str):
                                path = Path(transcript)
                                if (path.is_absolute() and path.name == f"agent-{agent}.jsonl"
                                        and path.parent.name == "subagents" and path.parent.parent.name == session):
                                    metadata = state.guard_excluded_paths(path.with_suffix(".meta.json"), policies, pinned=True)
                                    with state.capture_open(metadata) as handle:
                                        metadata_value = json.load(handle)
                                    correlation = metadata_value.get("toolUseId") if isinstance(metadata_value, dict) else None
                                    candidates = [item for item in bindings if correlation and item.get("tool_use_id") == correlation]
                                    if len(candidates) == 1:
                                        store.merge_locked(run, run.name, [{**candidates[0], "agent_id": agent,
                                                                           "missing": {key: value for key, value in
                                                                                       candidates[0].get("missing", {}).items()
                                                                                       if key != "agent_id"}}])
                    elif session == meta.get("session_id") or session in sessions or bindings:
                        candidates = bindings
                    else:
                        continue
                    open_phases = [item for item in candidates if isinstance(item.get("phase_id"), str)
                                   and re.fullmatch(r"[A-Za-z0-9_.-]+", item["phase_id"])
                                   and (run / "telemetry" / (item["phase_id"] + "-start.json")).is_file()
                                   and not (run / "telemetry" / (item["phase_id"] + "-end.json")).exists()]
                    interrupted_session = (payload["hook_event_name"] == "Interrupt" and active_session
                                           and not (run / "completion.json").exists())
                    if open_phases or interrupted_session:
                        if interrupted_session:
                            store.merge_locked(run, run.name, [{"kind": "session_observation", "event": "interrupt",
                                "host": host, "session_id": session, "at": datetime.now(timezone.utc).isoformat()}])
                        phase_ids = {item["phase_id"] for item in open_phases}
                        if payload["hook_event_name"] == "SubagentStop" and len(phase_ids) == 1:
                            turn = payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None
                            store.merge_locked(run, run.name, [{"kind": "agent_result", "host": host,
                                "phase_id": phase_ids.pop(), "session_id": session, "agent_id": agent,
                                "turn_id": turn, "at": datetime.now(timezone.utc).isoformat(),
                                "missing": {} if turn else {"turn_id": "Host did not provide a result turn ID"}}])
                        state.capture_usage_locked(run, policies)
                        captured += 1
            except (OSError, ValueError, TypeError, KeyError) as error:
                print(f"Usage hook failed for {run.name}: {error}", file=sys.stderr)
    return captured


def main(host):
    try:
        payload = json.load(sys.stdin)
        if isinstance(payload, dict) and payload.get("hook_event_name") in {"PreToolUse", "PostToolUse"}:
            record(payload, host)
        else:
            record_stop(payload, host)
    except (ValueError, OSError, TypeError, KeyError) as error:
        print(f"Usage hook failed: {error}", file=sys.stderr)
    print("{}")
