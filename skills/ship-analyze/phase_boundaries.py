"""Validate phase boundaries and associate host transcripts."""

import hashlib
import json
import re
from typing import Any, NamedTuple


class PhaseInputs(NamedTuple):
    starts: Any
    directory: Any
    run_dir: Any
    run_id: Any
    contract: Any
    declared_start: Any
    declared_end: Any
    observation_until: Any
    sessions: Any
    session_override: Any
    project: Any
    saved_items: Any
    run_read: Any
    read_bytes: Any
    at: Any
    agent_transcript: Any
    AGENT_PHASES: Any
    USAGE_FIELDS: Any


def collect_phases(inputs):
    starts = inputs.starts
    directory = inputs.directory
    run_dir = inputs.run_dir
    run_id = inputs.run_id
    contract = inputs.contract
    declared_start = inputs.declared_start
    declared_end = inputs.declared_end
    observation_until = inputs.observation_until
    sessions = inputs.sessions
    session_override = inputs.session_override
    project = inputs.project
    saved_items = inputs.saved_items
    run_read = inputs.run_read
    read_bytes = inputs.read_bytes
    at = inputs.at
    agent_transcript = inputs.agent_transcript
    AGENT_PHASES = inputs.AGENT_PHASES
    USAGE_FIELDS = inputs.USAGE_FIELDS
    phases, intervals, observed_ends, ocx_jobs, event_errors = [], [], [], [], []
    tool_use_by_phase = {}
    for path in sorted(starts, key=lambda p: p.name):
        try:
            start_bytes = read_bytes(path, run_dir)
            start = json.loads(start_bytes)
        except (OSError, ValueError):
            start = None
        if not isinstance(start, dict):
            event_errors.append(f"Malformed phase start: {path.name}")
            continue
        phase_id = start.get("phase_id")
        if not isinstance(phase_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", phase_id) or phase_id in {".", ".."}:
            event_errors.append(f"Invalid phase ID: {path.name}")
            continue
        if path.name != phase_id + "-start.json":
            event_errors.append(f"Noncanonical phase filename: {path.name}")
            continue
        end_path = directory / f"{phase_id}-end.json"
        end = run_read(end_path)
        end = end if isinstance(end, dict) else {}
        recorded_end_session = end.get("session_id") or ""
        bindings = [item for item in saved_items if item.get("kind") == "phase_binding"
                    and item.get("phase_id") == phase_id
                    and (not start.get("session_id") or item.get("session_id") == start.get("session_id"))]
        if not start.get("session_id") and not end.get("session_id"):
            bound_sessions = {item.get("session_id") for item in bindings if item.get("session_id")}
            if len(bound_sessions) == 1:
                end["session_id"] = bound_sessions.pop()
            elif len(bound_sessions) > 1:
                bindings = []
        for field in ("agent_id", "tool_use_id"):
            if not end.get(field) and not start.get(field):
                values = {item.get(field) for item in bindings if isinstance(item.get(field), str) and item.get(field)}
                if len(values) == 1:
                    end[field] = values.pop()
        first, last = at(start.get("at")), at(end.get("at"))
        valid = first is not None and last is not None and last >= first
        valid = valid and all(start.get(k) == end.get(k) for k in ("run_id", "workflow", "phase", "repo", "phase_id", "slice_id"))
        valid = valid and (start.get("session_id") or "") == recorded_end_session
        valid = valid and start.get("schema_version") == 2 and end.get("schema_version") == 2
        valid = valid and start.get("event") == "phase-start" and end.get("event") == "phase-end"
        valid = valid and end.get("status") in {"passed", "failed", "blocked", "interrupted"}
        valid = valid and start.get("run_id") == run_id and start.get("workflow") == contract.get("workflow")
        valid = valid and end.get("start_sha256") == hashlib.sha256(start_bytes).hexdigest()
        correlated_pair = valid
        open_phase = (not end_path.exists() and first is not None and observation_until is not None
                      and observation_until >= first and start.get("schema_version") == 2
                      and start.get("event") == "phase-start" and start.get("run_id") == run_id
                      and start.get("workflow") == contract.get("workflow"))
        if correlated_pair:
            observed_ends.append(last)
        if valid and ((declared_start and first < declared_start) or (declared_end and last > declared_end)):
            valid = False
            event_errors.append(f"Phase envelope outside declared run boundaries: {phase_id}")
        if not valid:
            event_errors.append(f"Incomplete/invalid phase: {phase_id}")
        seconds = (last - first).total_seconds() if valid else None
        if valid:
            intervals.append((first, last))
        phase = {"phase_id": phase_id, "phase": start.get("phase"), "repo": start.get("repo"), "slice_id": start.get("slice_id"),
                 "agent_id": end.get("agent_id") or start.get("agent_id"),
                 "tool_use_id": end.get("tool_use_id") or start.get("tool_use_id"), "round": start.get("round"),
                 "session_id": end.get("session_id") or start.get("session_id"),
                 "status": end.get("status") if valid else "unknown", "duration_seconds": seconds,
                 "end_reason": end.get("end_reason") if valid else None,
                 "checkpoint_path": end.get("checkpoint_path") if valid else None,
                 "usage": {field: None for field in USAGE_FIELDS}, "models": [], "requests": None,
                 "accounting_complete": False, "usage_source": None, "event_valid": valid,
                 "correlation_complete": False, "usage_complete": False, "usage_reasons": [],
                 "start_at": start.get("at"), "end_at": end.get("at") if valid else None}
        configured_models = {item.get("configured_model") for item in bindings
                             if isinstance(item.get("configured_model"), str) and item.get("configured_model")}
        if len(configured_models) == 1:
            phase["configured_model"] = configured_models.pop()
        elif len(configured_models) > 1:
            phase["configured_model_reason"] = "Conflicting configured models in dispatch bindings"
        else:
            phase["configured_model_reason"] = "Configured model unavailable at dispatch"
        if phase.get("phase") in AGENT_PHASES:
            phase["identity_reasons"] = {key: "Identifier not observed in the host dispatch or phase events"
                                         for key in ("session_id", "agent_id", "tool_use_id") if not phase.get(key)}
        if open_phase:
            phase["observation_end_at"] = observation_until.isoformat()
        tool_use_by_phase[phase_id] = end.get("tool_use_id") or start.get("tool_use_id")
        candidates = []
        requested_session = end.get("session_id") or start.get("session_id")
        candidates_sessions = ([requested_session] if requested_session in sessions else
                               [] if session_override and requested_session else sessions)
        for session in candidates_sessions:
            transcript, identifier = agent_transcript(project, session, start, end)
            if transcript:
                candidates.append((transcript, identifier))
        if (correlated_pair or open_phase) and len(candidates) == 1:
            transcript, identifier = candidates[0]
            phase.update(agent_id=identifier, correlation_complete=True)
            phase.get("identity_reasons", {}).pop("agent_id", None)
            ocx_jobs.append((phase, transcript, first, last if correlated_pair else observation_until))
        elif start.get("phase") not in AGENT_PHASES:
            # Command and user-wait phases have time, not artificial zero LLM usage.
            phase["accounting_complete"] = valid
        phases.append(phase)
    return phases, intervals, observed_ends, ocx_jobs, tool_use_by_phase, event_errors
