"""Codex transcript discovery and cumulative request accounting."""

from collections import Counter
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


def codex_parent_cumulative(parent, fork_ts):
    """Parent's largest cumulative total_tokens at or before the child's fork."""
    best = None
    for ts, _last, total in parent["token_events"]:
        value = total.get("total_tokens")
        if type(value) is not int or value < 0:
            continue
        if fork_ts is not None and ts is not None and ts > fork_ts:
            continue
        best = value if best is None else max(best, value)
    return best


def codex_earliest_batch_max(events):
    """Fallback fork baseline: the largest cumulative total_tokens in the earliest timestamp batch."""
    timed = [
        (ts, total.get("total_tokens"))
        for ts, _last, total in events
        if ts is not None and type(total.get("total_tokens")) is int and total["total_tokens"] >= 0
    ]
    if not timed:
        return None
    earliest = min(ts for ts, _ in timed)
    return max(value for ts, value in timed if ts == earliest)


def codex_thread_baseline(thread, threads_by_id):
    """(baseline, reason). A fork replays its parent's cumulative history; roots and fresh threads start at zero."""
    parent_id = thread.get("parent_thread_id")
    if not parent_id:
        return 0, None
    is_fork = thread.get("history_mode") == "legacy" or bool(thread.get("forked_from_id"))
    if not is_fork:
        return 0, None
    parent = threads_by_id.get(parent_id)
    if parent is None:
        fallback = codex_earliest_batch_max(thread["token_events"])
        if fallback is None:
            return (
                None,
                f"No parent rollout {parent_id!r} and no cumulative token_count to derive a fork baseline",
            )
        return fallback, None
    baseline = codex_parent_cumulative(parent, thread.get("start"))
    if baseline is None:
        return 0, None
    return baseline, None


def codex_thread_stream(thread, baseline):
    """Real (post-baseline, advancing) requests plus a segment-aware cumulative cross-check."""
    real, reasons = [], []
    per_request = 0
    cumulative_delta = 0
    valid = True
    floor = baseline
    prev = None
    last_real = None
    last_cum = None
    for index, (moment, last, total) in enumerate(thread["token_events"]):
        value = total.get("total_tokens")
        if type(value) is not int or value < 0:
            continue
        last_cum = value
        if prev is not None and value < prev:
            floor = 0
            last_real = None
        prev = value
        if value <= floor:
            continue
        if last_real is None:
            cumulative_delta += value - floor
            real.append((index, moment, last, total))
            last_real = value
        elif value > last_real:
            cumulative_delta += value - last_real
            real.append((index, moment, last, total))
            last_real = value
    for _index, _moment, last, _total in real:
        total_value = last.get("total_tokens") if isinstance(last, dict) else None
        if type(total_value) is int and total_value >= 0:
            per_request += total_value
        else:
            valid = False
    if last_cum is None:
        reasons.append("No cumulative token_count total for thread")
    if not real:
        reasons.append("No post-baseline token_count requests for thread")
    equal = valid and per_request == cumulative_delta
    reason = (
        None
        if equal
        else f"Per-request total {per_request if valid else 'unknown'} != cumulative delta {cumulative_delta}"
    )
    if not equal:
        reasons.append(reason)
    return {
        "baseline": baseline,
        "real": real,
        "reasons": reasons,
        "crosscheck": {
            "available": True,
            "equal": equal,
            "per_request_total": per_request if valid else None,
            "cumulative_delta": cumulative_delta,
            "baseline": baseline,
            "reason": reason,
        },
    }


def codex_model_at(moment, contexts):
    """Model from the last turn_context at or before a request timestamp."""
    if moment is None:
        return None
    chosen = None
    for ts, model in contexts:
        if ts is None or ts > moment:
            break
        chosen = model
    return chosen


def codex_observation_id(thread_id, event):
    """Identify a token event independently of its position in a rollout file."""
    moment, total = event[1], event[3].get("total_tokens")
    if moment is None or type(total) is not int:
        return None
    return f"{thread_id}#{moment.isoformat()}#{total}"


CODEX_ENV = "SHIP_ANALYZE_CODEX_TRANSCRIPTS"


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
                "session_id": meta.get("session_id"),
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
):
    """Codex rollout join: exact thread attribution, per-request usage, fork baseline, window split."""
    here = Path(__file__).resolve()
    workspace = workspace or (here.parents[3] if (here.parents[3] / ".agents").is_dir() else here.parents[2])
    tool_use_by_phase = tool_use_by_phase or {}
    session_windows = session_windows or {}
    declared = list(meta.get("session_ids") or ([meta.get("session_id")] if meta.get("session_id") else []))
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
    if declared and not declared_roots:
        notes.append("No Codex root conversation matches declared session ids in run window")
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
    for phase in [p for p in phases if p["phase"] in AGENT_PHASES]:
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
                resolved_path = codex_resolve_tool_call(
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
    if run_roots:
        per_root = []
        for root in run_roots:
            state = stream[root["thread_id"]]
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
