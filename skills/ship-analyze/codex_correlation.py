"""Match agent phases to Codex threads using recorded identities."""

from collections import Counter
import re


def match_phases(phases, meta, tool_use_by_phase, all_roots, all_subtrees, children, threads_by_id, notes, *,
                 records, resolve_tool_call, agent_phases):
    phase_rows = {}
    strict_identity = meta.get("usage_schema_version") == 1
    call_counts = Counter(
        (phase.get("session_id"), tool_use_by_phase.get(phase["phase_id"]))
        for phase in phases
        if tool_use_by_phase.get(phase["phase_id"])
    )
    ambiguous_calls = {identity for identity, count in call_counts.items() if count > 1}
    unknown_session_calls = {call for session, call in call_counts if not session}
    global_call_counts = Counter(
        tool_use_by_phase.get(phase["phase_id"])
        for phase in phases
        if tool_use_by_phase.get(phase["phase_id"])
    )
    for phase in [p for p in phases if p["phase"] in agent_phases]:
        aid = phase.get("agent_id")
        session_id = phase.get("session_id")
        session_id = (
            session_id if isinstance(session_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session_id) else ""
        )
        subtrees = all_subtrees
        if session_id:
            matched = [
                r for r in all_roots if r["thread_id"] == session_id or r.get("session_id") == session_id
            ]
            if len(matched) == 1:
                subtrees = {matched[0]["thread_id"]: all_subtrees[matched[0]["thread_id"]]}
            elif len(matched) > 1:
                phase["usage_reasons"] = [f"Ambiguous Codex root match for session_id: {session_id}"]
                continue
            else:
                if strict_identity:
                    phase["usage_reasons"] = [f"No Codex root matches recorded session_id: {session_id}"]
                    continue
                notes.append(
                    f"Phase {phase['phase_id']} session_id {session_id!r} matches no Codex root; searched all roots"
                )
        candidates = []
        if isinstance(aid, str) and aid:
            for subtree in subtrees.values():
                for parent in subtree:
                    candidates.extend(children.get((aid, parent), []))
            # Some Codex interfaces return the child thread ID rather than its
            # agent path. A thread ID still needs a parent in a proven root.
            for subtree in subtrees.values():
                thread = threads_by_id.get(aid)
                if thread and thread.get("parent_thread_id") in subtree and thread not in candidates:
                    candidates.append(thread)
        if not candidates and tool_use_by_phase.get(phase["phase_id"]):
            call = tool_use_by_phase[phase["phase_id"]]
            if strict_identity and (
                (phase.get("session_id"), call) in ambiguous_calls
                or call in unknown_session_calls
                and global_call_counts[call] > 1
            ):
                phase["usage_reasons"] = ["Tool call is bound to multiple phases"]
                continue
            resolved_paths = []
            search_roots = (
                [root for root in all_roots if root["thread_id"] in subtrees]
                if strict_identity and session_id
                else all_roots
            )
            for root in search_roots:
                resolved_path = resolve_tool_call(
                    root["path"], tool_use_by_phase[phase["phase_id"]], records=records
                )
                if resolved_path and resolved_path not in resolved_paths:
                    resolved_paths.append(resolved_path)
            if len(resolved_paths) == 1:
                for subtree in (subtrees if strict_identity and session_id else all_subtrees).values():
                    for parent in subtree:
                        candidates.extend(children.get((resolved_paths[0], parent), []))
            elif len(resolved_paths) > 1:
                phase["usage_reasons"] = [f"Ambiguous Codex agent_path match: {aid}"]
                continue
        if len(candidates) == 1:
            phase_rows[phase["phase_id"]] = candidates[0]
        elif len(candidates) > 1:
            phase["usage_reasons"] = [f"Ambiguous Codex agent_path match: {aid}"]
        elif not all_roots:
            phase["usage_reasons"] = ["No Codex orchestrator identified; cannot attribute phase usage"]
        else:
            phase["usage_reasons"] = [f"No Codex child transcript matches agent_id {aid!r} in run roots"]
    return phase_rows
