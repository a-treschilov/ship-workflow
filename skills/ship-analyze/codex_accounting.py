"""Codex transcript discovery and cumulative request accounting."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re

_usage_types_spec = importlib.util.spec_from_file_location(
    "ship_usage_types", Path(__file__).with_name("usage_types.py")
)
_usage_types = importlib.util.module_from_spec(_usage_types_spec)
_usage_types_spec.loader.exec_module(_usage_types)
USAGE_FIELDS = _usage_types.USAGE_FIELDS
AGENT_PHASES = _usage_types.AGENT_PHASES


_stream_spec = importlib.util.spec_from_file_location("ship_codex_stream", Path(__file__).with_name("codex_stream.py"))
_stream = importlib.util.module_from_spec(_stream_spec)
_stream_spec.loader.exec_module(_stream)
_correlation_spec = importlib.util.spec_from_file_location("ship_codex_correlation", Path(__file__).with_name("codex_correlation.py"))
_correlation = importlib.util.module_from_spec(_correlation_spec)
_correlation_spec.loader.exec_module(_correlation)
codex_parent_cumulative = _stream.codex_parent_cumulative
codex_earliest_batch_max = _stream.codex_earliest_batch_max
codex_thread_baseline = _stream.codex_thread_baseline
codex_thread_stream = _stream.codex_thread_stream
codex_model_at = _stream.codex_model_at
codex_observation_id = _stream.codex_observation_id


CODEX_ENV = "SHIP_ANALYZE_CODEX_TRANSCRIPTS"


def requests_after_wait_timeout(root, stream, first, last, windows, *, records, at, in_session_window):
    """Count real root requests after identified timed-out waits within the observation window."""
    if not first or not last or stream.get("reasons"):
        return None
    real_indices = {event[0] for event in stream["real"]}
    calls = set()
    pending_window = None
    count = 0
    token_index = -1
    indexed_events = root.get("token_events")
    session = root.get("session_id") or root["thread_id"]
    window_key = ("codex", session) if ("codex", session) in windows else (None, session)
    intervals = windows.get(window_key)
    for record in records(root["path"]):
        if not isinstance(record, dict) or record.get("_invalid"):
            return None
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        moment = at(record.get("timestamp"))
        in_window = bool(moment and first <= moment <= last and in_session_window(
            windows, session, moment, "codex"))
        window_id = (next((index for index, (start, end) in enumerate(intervals)
                           if start <= moment <= end), None) if in_window and intervals is not None
                     else 0 if in_window else None)
        kind = record.get("type")
        item_type = payload.get("type")
        if kind == "response_item" and item_type in {"function_call", "custom_tool_call"}:
            if payload.get("name") == "wait_agent" and isinstance(payload.get("call_id"), str):
                calls.add(payload["call_id"])
        elif kind == "response_item" and item_type in {"function_call_output", "custom_tool_call_output"}:
            if payload.get("call_id") not in calls:
                continue
            calls.remove(payload["call_id"])
            if moment is None:
                return None
            if not in_window:
                continue
            output = payload.get("output")
            if isinstance(output, str):
                try:
                    output = json.loads(output)
                except ValueError:
                    return None
            if not isinstance(output, dict) or type(output.get("timed_out")) is not bool:
                return None
            if output["timed_out"]:
                pending_window = window_id
        elif kind == "event_msg" and item_type == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict) or not isinstance(info.get("total_token_usage"), dict):
                continue
            token_index += 1
            if indexed_events is not None and token_index >= len(indexed_events) and in_window:
                return None
            if indexed_events is not None and token_index < len(indexed_events):
                last_usage = info.get("last_token_usage")
                current = (moment, last_usage if isinstance(last_usage, dict) else None,
                           info["total_token_usage"])
                if current != indexed_events[token_index]:
                    return None
            if token_index in real_indices:
                if moment is None and pending_window is not None:
                    return None
                if in_window and pending_window is not None and pending_window == window_id:
                    count += 1
                pending_window = None
    if indexed_events is not None and token_index + 1 < len(indexed_events):
        return None
    return count


def codex_roots():
    """(dated_roots, flat_roots) for Codex rollout transcripts; env override replaces defaults."""
    override = os.environ.get(CODEX_ENV)
    if override:
        flat = [Path(part).expanduser() for part in override.split(":") if part.strip()]
        return [], flat
    dated = [Path.home() / ".codex" / "sessions", Path.home() / ".codex-personal" / "sessions"]
    flat = [Path.home() / ".codex-personal" / "archived_sessions"]
    return dated, flat


def codex_candidate_files(wall_start, wall_end, *, roots=codex_roots):
    """Rollout files inside the run window (date dirs for dated roots; flat roots unfiltered)."""
    dated, flat = roots()
    seen = set()

    def unique(path):
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if key in seen:
            return None
        seen.add(key)
        return path

    if wall_start:
        start = (wall_start - timedelta(days=1)).date()
        upper = wall_end if wall_end else datetime.now(timezone.utc)
        end = upper.date() + timedelta(days=1)
        day = start
        while day <= end:
            rel = f"{day.year:04d}/{day.month:02d}/{day.day:02d}"
            for root in dated:
                if not root.is_dir():
                    continue
                for path in sorted((root / rel).glob("rollout-*.jsonl")):
                    item = unique(path)
                    if item:
                        yield item
            day += timedelta(days=1)
    for root in flat:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("rollout-*.jsonl")):
            item = unique(path)
            if item:
                yield item


def codex_session_meta(path, records):
    """First session_meta payload of a rollout file; None if absent/malformed."""
    for record in records(path):
        if isinstance(record, dict) and record.get("type") == "session_meta":
            payload = record.get("payload")
            return payload if isinstance(payload, dict) else None
    return None


def build_codex_index(wall_start, wall_end, *, records, at, roots=codex_roots):
    """One streaming pass: thread metadata, per-request token_count events, and turn contexts."""
    threads = []
    for path in codex_candidate_files(wall_start, wall_end, roots=roots):
        meta = codex_session_meta(path, records)
        if not meta:
            continue
        thread_id = meta.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            continue
        start = at(meta.get("timestamp"))
        if wall_end and start and start > wall_end:
            continue
        token_events = []
        turn_contexts = []
        context_samples = []
        for record in records(path):
            if not isinstance(record, dict) or record.get("_invalid"):
                continue
            rtype = record.get("type")
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if rtype == "turn_context":
                model = payload.get("model")
                if isinstance(model, str) and model:
                    turn_contexts.append((at(record.get("timestamp")), model))
            elif rtype == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info")
                if not isinstance(info, dict):
                    continue
                total = info.get("total_token_usage")
                if not isinstance(total, dict):
                    continue
                last = info.get("last_token_usage")
                window = info.get("model_context_window")
                used = last.get("input_tokens") if isinstance(last, dict) else None
                moment = at(record.get("timestamp"))
                if (
                    moment
                    and type(window) is int
                    and window > 0
                    and type(used) is int
                    and 0 <= used <= window
                ):
                    context_samples.append(
                        {"at": moment.isoformat(), "input_tokens": used, "window_tokens": window}
                    )
                token_events.append(
                    (at(record.get("timestamp")), last if isinstance(last, dict) else None, total)
                )
        threads.append(
            {
                "path": path,
                "thread_id": thread_id,
                "session_id": meta.get("session_id") if isinstance(meta.get("session_id"), str) else None,
                "parent_thread_id": meta.get("parent_thread_id"),
                "forked_from_id": meta.get("forked_from_id"),
                "history_mode": meta.get("history_mode"),
                "agent_path": meta.get("agent_path"),
                "cwd": meta.get("cwd"),
                "thread_source": meta.get("thread_source"),
                "start": start,
                "token_events": token_events,
                "turn_contexts": turn_contexts,
                "context_samples": context_samples,
            }
        )
    return threads


def codex_usage_sums(rows, models):
    """Map Codex per-request usage to USAGE_FIELDS; missing/invalid counters are null."""
    values = {f: [] for f in USAGE_FIELDS}
    reasons = []
    if not rows:
        reasons.append("No per-request usage records for thread")
    for response_id, moment, usage in rows:
        if not isinstance(usage, dict):
            reasons.append(f"Missing usage record: {response_id}")
            for f in USAGE_FIELDS:
                values[f].append(None)
            continue
        inp = usage.get("input_tokens")
        cached = usage.get("cached_input_tokens")
        write = usage.get("cache_write_input_tokens")
        out = usage.get("output_tokens")
        fresh = None
        if type(inp) is int and inp >= 0 and type(cached) is int and cached >= 0:
            if cached <= inp:
                fresh = inp - cached
            else:
                reasons.append(f"Cached input exceeds input_tokens: {response_id}")
        else:
            if type(inp) is not int or inp < 0:
                reasons.append(f"Invalid/missing input_tokens: {response_id}")
            if type(cached) is not int or cached < 0:
                reasons.append(f"Invalid/missing cached_input_tokens: {response_id}")
        out_val = out if type(out) is int and out >= 0 else None
        if out_val is None:
            reasons.append(f"Invalid/missing output_tokens: {response_id}")
        cached_val = cached if type(cached) is int and cached >= 0 else None
        write_val = write if type(write) is int and write >= 0 else None
        if write_val is None:
            reasons.append(f"Invalid/missing cache_write_input_tokens: {response_id}")
        values["input_tokens"].append(fresh)
        values["output_tokens"].append(out_val)
        values["cache_read_input_tokens"].append(cached_val)
        values["cache_creation_input_tokens"].append(write_val)
    if len(models) == 0:
        reasons.append("Unknown model (no turn_context record)")
    sums = {
        f: sum(values[f]) if values[f] and all(v is not None for v in values[f]) else None
        for f in USAGE_FIELDS
    }
    complete = all(v is not None for v in sums.values()) and not reasons
    return sums, sorted(models), len(rows), complete, sorted(set(reasons))


def codex_resolve_tool_call(path, tool_use_id, *, records):
    """Return the child agent_path linked to a spawn_agent/followup_task tool call, or None."""
    call_id = None
    for record in records(path):
        if not isinstance(record, dict) or record.get("_invalid"):
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict) or record.get("type") != "response_item":
            continue
        if payload.get("type") == "function_call" and payload.get("name") in ("spawn_agent", "followup_task"):
            if payload.get("call_id") == tool_use_id or payload.get("id") == tool_use_id:
                call_id = payload.get("call_id") or payload.get("id")
                break
    if not call_id:
        return None
    for record in records(path):
        if not isinstance(record, dict) or record.get("_invalid"):
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict) or record.get("type") != "response_item":
            continue
        if payload.get("type") == "function_call_output" and payload.get("call_id") == call_id:
            output = payload.get("output")
            if isinstance(output, str):
                try:
                    parsed = json.loads(output)
                except ValueError:
                    return None
                if isinstance(parsed, dict) and isinstance(parsed.get("task_name"), str):
                    return parsed["task_name"]
    return None


def codex_join(
    project,
    phases,
    wall_start,
    wall_end,
    meta,
    tool_use_by_phase=None,
    workspace=None,
    observations=None,
    session_windows=None,
    *,
    records,
    at,
    roots,
    in_session_window,
    model_breakdown,
    transcript_subtotals,
    include_wait_metrics=True,
    session_filter=None,
):
    """Codex rollout join: exact thread attribution, per-request usage, fork baseline, window split."""
    here = Path(__file__).resolve()
    workspace = workspace or (here.parents[3] if (here.parents[3] / ".agents").is_dir() else here.parents[2])
    tool_use_by_phase = tool_use_by_phase or {}
    session_windows = session_windows or {}
    declared = ([session_filter] if session_filter else
                list(meta.get("session_ids") or ([meta.get("session_id")] if meta.get("session_id") else [])))
    if not session_filter:
        for phase in phases:
            session_id = phase.get("session_id")
            if isinstance(session_id, str) and session_id:
                declared.append(session_id)
    declared = sorted({s for s in declared if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_-]+", s)})
    threads = build_codex_index(wall_start, wall_end, records=records, at=at, roots=roots)
    threads_by_id = {}
    for t in threads:
        threads_by_id.setdefault(t["thread_id"], t)
    available = bool(threads)
    children = {}
    all_roots = []
    root_seen = set()
    for t in threads:
        ap = t["agent_path"]
        parent = t["parent_thread_id"]
        if ap:
            children.setdefault((ap, parent), []).append(t)
        elif t["thread_source"] == "user" and t["cwd"] == str(workspace):
            if t["thread_id"] not in root_seen:
                root_seen.add(t["thread_id"])
                all_roots.append(t)
    ambiguous_session_filter = False
    if session_filter:
        all_roots = [root for root in all_roots
                     if session_filter == root["thread_id"] or session_filter == root.get("session_id")]
        if len(all_roots) > 1:
            ambiguous_session_filter = True
            all_roots = []

    def subtree_of(root):
        tree = {root["thread_id"]}
        frontier = [root["thread_id"]]
        while frontier:
            nxt = []
            for parent in frontier:
                for (_ap, par), lst in children.items():
                    if par == parent:
                        for child in lst:
                            if child["thread_id"] not in tree:
                                tree.add(child["thread_id"])
                                nxt.append(child["thread_id"])
            frontier = nxt
        return tree

    all_subtrees = {root["thread_id"]: subtree_of(root) for root in all_roots}
    declared_roots = [t for t in all_roots if t["thread_id"] in declared or t.get("session_id") in declared]
    matched_declared = {
        session
        for session in declared
        if any(root["thread_id"] == session or root.get("session_id") == session for root in declared_roots)
    }
    relevant_declared = {
        session
        for session in declared
        if not session_windows or ("codex", session) in session_windows or (None, session) in session_windows
    }
    missing_declared = sorted(relevant_declared - matched_declared)
    notes = []
    if ambiguous_session_filter:
        notes.append(f"Ambiguous Codex root match for session override: {session_filter}")
    if declared and not declared_roots:
        notes.append("No Codex root conversation matches declared session ids in run window")
    allowed_sessions = {session_filter} if session_filter else set()
    if session_filter:
        allowed_sessions.update(root[key] for root in all_roots for key in ("thread_id", "session_id") if root.get(key))
    eligible_phases = [phase for phase in phases if not session_filter or not phase.get("session_id")
                       or phase.get("session_id") in allowed_sessions]
    for phase in phases:
        if phase not in eligible_phases and phase.get("phase") in AGENT_PHASES:
            phase["usage_reasons"] = ["Phase belongs to a different session"]
    phase_rows = _correlation.match_phases(
        eligible_phases, meta, tool_use_by_phase, all_roots, all_subtrees, children, threads_by_id, notes,
        records=records, resolve_tool_call=codex_resolve_tool_call, agent_phases=AGENT_PHASES,
    )
    stream = {}
    for t in threads:
        baseline, base_reason = codex_thread_baseline(t, threads_by_id)
        contexts = sorted(
            [(ts, m) for ts, m in t["turn_contexts"] if ts is not None], key=lambda item: item[0]
        )
        if baseline is None:
            state = {
                "baseline": None,
                "real": [],
                "reasons": [base_reason] if base_reason else [],
                "crosscheck": {"available": False, "equal": None, "reason": base_reason, "baseline": None},
            }
        else:
            state = codex_thread_stream(t, baseline)
        state["contexts"] = contexts
        stream[t["thread_id"]] = state
    matched_agent_threads = {t["thread_id"] for t in phase_rows.values()}
    phases_of_thread = {}
    for phase in [p for p in phases if p["phase"] in AGENT_PHASES]:
        thread = phase_rows.get(phase["phase_id"])
        if thread is None:
            continue
        first, last = at(phase.get("start_at")), at(phase.get("end_at") or phase.get("observation_end_at"))
        if first is None or last is None:
            continue
        phases_of_thread.setdefault(thread["thread_id"], []).append((phase, first, last))
    phase_events = {p["phase_id"]: [] for p in phases if p["phase"] in AGENT_PHASES}
    for tid, plist in phases_of_thread.items():
        for event in stream.get(tid, {}).get("real", []):
            moment = event[1]
            matches = [p for (p, first, last) in plist if moment is not None and first <= moment <= last]
            if len(matches) == 1:
                phase_events[matches[0]["phase_id"]].append(event)
    for phase in [p for p in phases if p["phase"] in AGENT_PHASES]:
        thread = phase_rows.get(phase["phase_id"])
        if thread is None:
            if not phase["usage_reasons"]:
                phase["usage_reasons"] = ["Phase not correlated to a Codex thread"]
            continue
        state = stream[thread["thread_id"]]
        events = phase_events.get(phase["phase_id"], [])
        reasons = list(state["reasons"])
        if not events:
            sums = {field: None for field in USAGE_FIELDS}
            models, count, complete = [], 0, False
            reasons.append("No token_count requests inside phase window; absence is not zero usage")
        else:
            resolved = [codex_model_at(event[1], state["contexts"]) for event in events]
            models = sorted({m for m in resolved if m})
            if any(m is None for m in resolved):
                reasons.append("Unknown model for some requests (no turn_context at or before request)")
            rows = [(f"{thread['thread_id']}#{event[0]}", event[1], event[2]) for event in events]
            sums, models, count, complete, usage_reasons = codex_usage_sums(rows, models)
            reasons.extend(usage_reasons)
            if any(m is None for m in resolved):
                complete = False
            if not state["crosscheck"].get("equal", False):
                complete = False
        phase["transcript"] = {
            "usage": sums,
            "models": models,
            "requests": count,
            "complete": complete,
            "reasons": reasons or [],
        }
        phase["ocx"] = {
            "source": "codex per-request usage (token_count last_usage; fork-baseline; window attribution)",
            "usage": sums,
            "models": models,
            "requests": count,
            "complete": complete,
            "reasons": reasons,
            "thread_id": thread["thread_id"],
            "agent_path": thread["agent_path"],
            "baseline": state["baseline"],
            "vs_transcript": {
                "requests_equal": True,
                "transcript_output_tokens": sums["output_tokens"],
                "output_tokens_equal": True,
                "disagreements": {},
            },
            "crosscheck": state["crosscheck"],
        }
        phase.update(
            usage=sums,
            models=models,
            requests=count,
            usage_source="codex per-request usage (token_count last_usage; fork-baseline; window attribution)",
            usage_complete=complete,
            usage_reasons=reasons,
            correlation_complete=True,
            accounting_complete=phase.get("event_valid", True) and complete,
        )
        individual = []
        for event in events:
            request_id = f"{thread['thread_id']}#{event[0]}"
            values, _, _, _, _ = codex_usage_sums([(request_id, event[1], event[2])], models)
            individual.append(
                {"usage": {field: value for field, value in values.items() if value is not None}}
            )
        if individual:
            phase["known_subtotals"] = transcript_subtotals(individual)
        if observations is not None:
            for event in events:
                model = codex_model_at(event[1], state["contexts"])
                request_id = codex_observation_id(thread["thread_id"], event)
                if request_id is None:
                    continue
                item_usage, _, _, _, _ = codex_usage_sums(
                    [(request_id, event[1], event[2])], [model] if model else []
                )
                observations.append(
                    {
                        "kind": "request",
                        "host": "codex",
                        "scope": "phase",
                        "phase_id": phase["phase_id"],
                        "session_id": phase.get("session_id"),
                        "agent_id": phase.get("agent_id"),
                        "thread_id": thread["thread_id"],
                        "request_id": request_id,
                        "at": event[1].isoformat() if event[1] else None,
                        "models": [model] if model else [],
                        "usage": item_usage,
                        "source": phase["usage_source"],
                    }
                )
        if events:
            phase["model_breakdown"] = model_breakdown(
                [
                    (
                        codex_model_at(event[1], state["contexts"]),
                        (f"{thread['thread_id']}#{event[0]}", event[1], event[2]),
                    )
                    for event in events
                ],
                "codex",
            )
    phase_bound_roots = [
        root for root in all_roots if all_subtrees[root["thread_id"]] & matched_agent_threads
    ]
    run_root_ids = {root["thread_id"] for root in declared_roots + phase_bound_roots}
    run_subtrees = set().union(*(all_subtrees[tid] for tid in run_root_ids)) if run_root_ids else set()
    other_roots = {
        t["thread_id"]
        for t in threads
        if t["thread_source"] == "user"
        and t["cwd"]
        and t["cwd"] != str(workspace)
        and t["thread_id"] not in run_root_ids
    }
    other_threads = set(other_roots)
    changed = True
    while changed:
        before = len(other_threads)
        other_threads.update(t["thread_id"] for t in threads if t.get("parent_thread_id") in other_threads)
        changed = len(other_threads) != before
    buckets = {
        k: set()
        for k in (
            "in_phase",
            "in_run_outside_phases",
            "outside_run",
            "unknown_time",
            "ambiguous",
            "other_sessions",
        )
    }
    thread_buckets = {t["thread_id"]: {k: set() for k in buckets} for t in threads}
    for t in threads:
        tid = t["thread_id"]
        plist = phases_of_thread.get(tid, [])
        for event in stream.get(tid, {}).get("real", []):
            event_id = f"{tid}#{event[0]}"
            moment = event[1]
            if moment is None:
                bucket = "unknown_time"
                if tid in run_root_ids:
                    stream[tid]["reasons"].append("Orchestrator request has unknown timestamp")
            elif (wall_start and moment < wall_start) or (wall_end and moment > wall_end):
                bucket = "outside_run"
            elif tid in other_threads and tid not in matched_agent_threads:
                bucket = "other_sessions"
            elif tid in run_root_ids and not in_session_window(
                session_windows, t.get("session_id") or tid, moment, "codex"
            ):
                bucket = "other_sessions"
            elif tid not in run_root_ids and tid not in matched_agent_threads:
                bucket = "ambiguous"
            else:
                matches = [p for (p, first, last) in plist if first <= moment <= last]
                if len(matches) == 1:
                    bucket = "in_phase"
                elif len(matches) > 1:
                    bucket = "ambiguous"
                else:
                    bucket = "in_run_outside_phases"
            buckets[bucket].add(event_id)
            thread_buckets[tid][bucket].add(event_id)
    coverage = {k: {"requests": len(v), "request_ids": sorted(v)} for k, v in buckets.items()}
    agents = {}
    for t in threads:
        tid = t["thread_id"]
        if tid not in matched_agent_threads:
            continue
        state = stream[tid]
        real = state["real"]
        in_window = [
            e for e in real if wall_start and wall_end and e[1] is not None and wall_start <= e[1] <= wall_end
        ]
        outside_phases = [
            e
            for e in in_window
            if not any(first <= e[1] <= last for (_p, first, last) in phases_of_thread.get(tid, []))
        ]
        resolved = [codex_model_at(e[1], state["contexts"]) for e in real]
        models = sorted({m for m in resolved if m})
        total_sums, total_models, total_count, total_complete, total_reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in real], models
        )
        in_sums, _, in_count, in_complete, in_reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in in_window], models
        )
        out_sums, _, out_count, out_complete, out_reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in outside_phases], models
        )
        tb = thread_buckets.get(tid, {k: set() for k in buckets})
        label = t["agent_path"] or tid
        agents[label] = {
            "thread_id": tid,
            "agent_path": t["agent_path"],
            "parent_thread_id": t["parent_thread_id"],
            "total": {
                **total_sums,
                "requests": total_count,
                "models": total_models,
                "complete": total_complete,
                "reasons": total_reasons,
            },
            "transcript_wide_total": {
                **total_sums,
                "requests": total_count,
                "models": total_models,
                "complete": total_complete,
                "reasons": total_reasons,
            },
            "in_run": {
                **in_sums,
                "requests": in_count,
                "models": models,
                "complete": in_complete,
                "reasons": in_reasons,
            },
            "outside_recorded_phases": {
                **out_sums,
                "requests": out_count,
                "models": models,
                "complete": out_complete,
                "reasons": out_reasons,
            },
            "buckets": {k: len(v) for k, v in tb.items()},
            "outside_run": {
                "requests": len(tb.get("outside_run", set())),
                "complete": in_complete,
                "reasons": [],
            },
            "unknown_time": {
                "requests": len(tb.get("unknown_time", set())),
                "complete": in_complete,
                "reasons": [],
            },
            "ambiguous": {
                "requests": len(tb.get("ambiguous", set())),
                "complete": in_complete,
                "reasons": [],
            },
        }
    phase_bound_roots = [
        root for root in all_roots if all_subtrees[root["thread_id"]] & matched_agent_threads
    ]
    run_roots = []
    run_root_seen = set()
    for root in declared_roots + phase_bound_roots:
        if root["thread_id"] not in run_root_seen:
            run_root_seen.add(root["thread_id"])
            run_roots.append(root)
    run_roots.sort(key=lambda root: root["thread_id"])
    run_root_ids = {root["thread_id"] for root in run_roots}
    run_subtrees = set().union(*(all_subtrees[tid] for tid in run_root_ids)) if run_root_ids else set()
    orchestrator_usage = None
    timeout_counts = []
    if run_roots:
        per_root = []
        for root in run_roots:
            state = stream[root["thread_id"]]
            if include_wait_metrics:
                timeout_counts.append(requests_after_wait_timeout(
                    root, state, wall_start, wall_end, session_windows, records=records,
                    at=at, in_session_window=in_session_window))
            rows_in_window = [
                e
                for e in state["real"]
                if wall_start
                and wall_end
                and e[1] is not None
                and wall_start <= e[1] <= wall_end
                and in_session_window(
                    session_windows, root.get("session_id") or root["thread_id"], e[1], "codex"
                )
            ]
            resolved = [codex_model_at(e[1], state["contexts"]) for e in rows_in_window]
            models = sorted({m for m in resolved if m})
            sums, rmodels, rcount, rcomplete, rreasons = codex_usage_sums(
                [(f"{root['thread_id']}#{e[0]}", e[1], e[2]) for e in rows_in_window], models
            )
            if any(m is None for m in resolved):
                rreasons = sorted(
                    set(rreasons) | {"Unknown model for some requests (no turn_context at or before request)"}
                )
                rcomplete = False
            if state["reasons"]:
                rreasons = sorted(set(rreasons) | set(state["reasons"]))
                rcomplete = False
            if observations is not None:
                for event, model in zip(rows_in_window, resolved):
                    request_id = codex_observation_id(root["thread_id"], event)
                    if request_id is None:
                        continue
                    usage, _, _, _, _ = codex_usage_sums(
                        [(request_id, event[1], event[2])], [model] if model else []
                    )
                    observations.append(
                        {
                            "kind": "request",
                            "host": "codex",
                            "scope": "orchestrator",
                            "session_id": root.get("session_id"),
                            "thread_id": root["thread_id"],
                            "request_id": request_id,
                            "at": event[1].isoformat() if event[1] else None,
                            "models": [model] if model else [],
                            "usage": usage,
                            "source": "codex token_count last_usage",
                        }
                    )
            per_root.append((root, sums, rmodels, rcount, rcomplete, rreasons))
        sums = {}
        for field in USAGE_FIELDS:
            values = [item[1][field] for item in per_root]
            sums[field] = sum(values) if values and all(v is not None for v in values) else None
        orchestrator_usage = {
            **sums,
            "requests": sum(item[3] for item in per_root),
            "models": sorted({m for item in per_root for m in item[2]}),
            "complete": all(item[4] for item in per_root),
            "reasons": sorted({reason for item in per_root for reason in item[5]}),
            "roots": [
                {
                    "thread_id": root["thread_id"],
                    "session_id": root.get("session_id"),
                    **root_sums,
                    "requests": root_count,
                    "models": root_models,
                    "complete": root_complete,
                    "reasons": root_reasons,
                    "context": next(
                        (
                            sample
                            for sample in reversed(root.get("context_samples", []))
                            if wall_start
                            and at(sample["at"]) >= wall_start
                            and (not wall_end or at(sample["at"]) <= wall_end)
                        ),
                        None,
                    ),
                }
                for root, root_sums, root_models, root_count, root_complete, root_reasons in per_root
            ],
        }
        if meta.get("usage_schema_version") == 1 and missing_declared:
            orchestrator_usage["known_requests"] = orchestrator_usage["requests"]
            orchestrator_usage["requests"] = None
            orchestrator_usage["complete"] = False
            orchestrator_usage["reasons"].append(
                "Missing declared Codex sessions: " + ", ".join(missing_declared)
            )
    timeout_count = (sum(timeout_counts) if timeout_counts and all(value is not None for value in timeout_counts)
                     and not missing_declared else None)
    timeout_reason = None
    if not include_wait_metrics:
        timeout_reason = "Wait metrics are omitted during usage capture"
    elif not run_roots:
        timeout_reason = "No unambiguous Codex root transcript is available"
    elif missing_declared:
        timeout_reason = "A declared Codex session transcript is unavailable"
    elif timeout_count is None:
        timeout_reason = "A Codex root transcript is incomplete, ambiguous or changed during analysis"
    other_sessions = {}
    uncorrelated = {}
    for t in threads:
        tid = t["thread_id"]
        if tid in matched_agent_threads or tid in run_root_ids:
            continue
        state = stream[tid]
        rows_in_window = [
            e
            for e in state["real"]
            if wall_start and wall_end and e[1] is not None and wall_start <= e[1] <= wall_end
        ]
        if not rows_in_window:
            continue
        resolved = [codex_model_at(e[1], state["contexts"]) for e in rows_in_window]
        models = sorted({m for m in resolved if m})
        sums, smodels, count, complete, reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in rows_in_window], models
        )
        bucket = {**sums, "requests": count, "models": smodels, "complete": complete, "reasons": reasons}
        if run_roots and t.get("agent_path") and t.get("parent_thread_id") in run_subtrees:
            uncorrelated[t["agent_path"] or tid] = bucket
        elif tid in other_threads:
            other_sessions[tid] = bucket
    notes = list(dict.fromkeys(notes))
    return {
        "available": available,
        "reason": None
        if available
        else f"no Codex rollout transcripts found in {os.environ.get(CODEX_ENV) or 'default dirs'}",
        "source": (
            os.environ.get(CODEX_ENV)
            or "~/.codex/sessions, ~/.codex-personal/sessions, ~/.codex-personal/archived_sessions"
        ),
        "join": "codex thread/agent exact join (agent_path + parent_thread_id)",
        "agents": agents,
        "orchestrator": orchestrator_usage,
        "requests_after_wait_timeout": {"requests": timeout_count, "host": "codex",
                                         "scope": "root sessions in the observation window", "reason": timeout_reason},
        "coverage": coverage,
        "other_sessions_in_window": other_sessions,
        "uncorrelated_agents_in_window": uncorrelated,
        "unattributed_in_window": {
            "requests": 0,
            "complete": True,
            "reasons": [],
            "note": "Every Codex request belongs to a rollout thread",
        },
        "notes": notes,
        "scope": "phase usage is per-request and window-scoped, orchestrator/coverage are window-scoped",
    }
