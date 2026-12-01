"""Read-only, run-scoped phase accounting. Unknown usage is never a zero estimate."""

from datetime import datetime
import copy
from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re

_usage_types_spec = importlib.util.spec_from_file_location("ship_usage_types", Path(__file__).with_name("usage_types.py"))
_usage_types = importlib.util.module_from_spec(_usage_types_spec)
_usage_types_spec.loader.exec_module(_usage_types)
USAGE_FIELDS = _usage_types.USAGE_FIELDS
AGENT_PHASES = _usage_types.AGENT_PHASES
_run_io_spec = importlib.util.spec_from_file_location("ship_telemetry_run_io", Path(__file__).with_name("run_io.py"))
_run_io = importlib.util.module_from_spec(_run_io_spec)
_run_io_spec.loader.exec_module(_run_io)


def read(path):
    try:
        value = json.loads(Path(path).read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def read_run(path, run_dir):
    value = _run_io.read_json(path, run_dir)
    return value if isinstance(value, dict) else None


def at(text):
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return value if value.tzinfo else None
    except (ValueError, AttributeError):
        return None


def records(path):
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    value = json.loads(line)
                    yield value if isinstance(value, dict) else {"_invalid": True}
                except ValueError:
                    if line.strip():
                        yield {"_invalid": True}
    except OSError:
        yield {"_invalid": True}


def agent_transcript(project, session_id, start, end):
    directory = project / session_id / "subagents"
    identifier = end.get("agent_id") or start.get("agent_id")
    if identifier and re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        path = directory / f"agent-{identifier}.jsonl"
        if path.is_file():
            return path, identifier
    correlation = end.get("tool_use_id") or start.get("tool_use_id")
    if correlation:
        hits = []
        for path in directory.glob("agent-*.meta.json"):
            meta = read(path) or {}
            if meta.get("toolUseId") == correlation:
                hits.append(path.with_name(path.name.replace(".meta.json", ".jsonl")))
        if len(hits) == 1 and hits[0].is_file():
            return hits[0], hits[0].stem.removeprefix("agent-")
    return None, identifier


def collect_requests(path):
    """Collapse replays/chunks before attribution; never infer an owner from timing alone."""
    entries, reasons = {}, []
    for record in records(path):
        if record.get("_invalid"):
            reasons.append("Malformed transcript record")
            continue
        if record.get("type") != "assistant":
            continue
        msg = record.get("message")
        if not isinstance(msg, dict):
            reasons.append("Malformed assistant message")
            continue
        if msg.get("model") == "<synthetic>":
            continue
        identifier = record.get("requestId") or msg.get("id") or record.get("uuid")
        if not isinstance(identifier, str) or not identifier:
            reasons.append("Assistant request has no identifier")
            continue
        entry = entries.setdefault(identifier, {"id": identifier, "timestamps": set(), "models": set(), "usage": {}, "invalid": set(), "unknown_time": False})
        moment = at(record.get("timestamp"))
        if moment is None:
            entry["unknown_time"] = True
        else:
            entry["timestamps"].add(moment)
        if isinstance(msg.get("model"), str) and msg["model"]:
            entry["models"].add(msg["model"])
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            continue
        for field in USAGE_FIELDS:
            if field not in usage:
                continue
            number = usage[field]
            if type(number) is int and number >= 0:
                entry["usage"][field] = max(number, entry["usage"].get(field, 0))
            else:
                entry["invalid"].add(field)
    for entry in entries.values():
        entry["timestamp"] = min(entry["timestamps"], default=None)
        for field in entry["invalid"]:
            entry["usage"].pop(field, None)
    return entries, sorted(set(reasons))


def transcript_sums(entries, uncertain=False):
    entries = list(entries)
    sums = {f: sum(e["usage"][f] for e in entries) if entries and not uncertain and all(f in e["usage"] for e in entries) else None for f in USAGE_FIELDS}
    models = sorted({m for e in entries for m in e["models"]})
    complete = not uncertain and all(v is not None for v in sums.values()) and all(len(e["models"]) == 1 for e in entries)
    return sums, models, len(entries), complete


def transcript_subtotals(entries):
    """Preserve observed counters even when the total for a field is unknown."""
    entries = list(entries)
    return {
        field: {
            "tokens": sum(entry["usage"][field] for entry in entries if field in entry["usage"]),
            "known_requests": sum(field in entry["usage"] for entry in entries),
            "observed_requests": len(entries),
        }
        for field in USAGE_FIELDS
    }


def model_breakdown(entries, source, rows_by_id=None):
    """Return attributable model groups, retaining unknown counters as null."""
    groups = {}
    for entry in entries:
        if source == "codex":
            model, row = entry
        elif source == "ocx":
            row = (rows_by_id or {}).get(entry["id"])
            model = row.get("model") if row else None
        else:
            models = entry["models"]
            model = next(iter(models)) if len(models) == 1 else None
            row = entry
        if not isinstance(model, str) or not model:
            continue
        groups.setdefault(model, []).append(row)
    result = []
    for model, rows in sorted(groups.items()):
        if source == "codex":
            usage, _, count, complete, _ = codex_usage_sums(rows, [model])
        elif source == "ocx":
            sums = ocx_sums(rows)
            usage = {"input_tokens": sums["fresh_input_tokens"], **{f: sums[f] for f in USAGE_FIELDS if f != "input_tokens"}}
            count, complete = sums["requests"], sums["complete"]
        else:
            usage, _, count, complete = transcript_sums(rows)
        result.append({"model": model, "requests": count, "usage": usage, "complete": complete})
    return result if len(result) > 1 else None


def request_usage(path, start_time, end_time, owner=None, seen=None):
    """Compatibility helper; callers must resolve phase ownership before summing."""
    entries, reasons = collect_requests(path)
    selected = [e for e in entries.values() if e["timestamp"] is not None and start_time <= e["timestamp"] <= end_time]
    return transcript_sums(selected, bool(reasons) or any(e["unknown_time"] for e in entries.values()))


OCX_LOG = Path.home() / ".opencodex/usage.jsonl"
RE_OCX_ID = re.compile(r"ocx-[0-9a-f]+")


def transcript_requests(path):
    """requestId -> first assistant timestamp for requests routed through ocx."""
    found = {}
    for record in records(path):
        rid = record.get("requestId")
        if record.get("type") != "assistant" or not isinstance(rid, str) or not RE_OCX_ID.fullmatch(rid):
            continue
        moment = at(record.get("timestamp"))
        if rid not in found or (moment is not None and (found[rid] is None or moment < found[rid])):
            found[rid] = moment
    return found


def read_ocx_log(wanted, window):
    """One streaming pass: rows for exactly `wanted` ids plus every row inside `window` (ms)."""
    by_id, in_window = {}, {}
    try:
        with OCX_LOG.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                rid = row.get("requestId") if isinstance(row, dict) else None
                if not isinstance(rid, str):
                    continue
                if rid in wanted:
                    if rid in by_id and by_id[rid] != row:
                        by_id[rid] = {**row, "_ambiguous": True}
                    else:
                        by_id[rid] = row
                stamp = row.get("timestamp")
                if window and type(stamp) is int and window[0] <= stamp <= window[1]:
                    in_window[rid] = row
    except OSError:
        return None, None
    return by_id, in_window


def ocx_sums(rows, expected_ids=None):
    """Strict normalized counters; OCX input includes both cache counters."""
    rows = list(rows)
    expected = set(expected_ids) if expected_ids is not None else None
    found = {r.get("requestId") for r in rows}
    missing = sorted(expected - found) if expected is not None else []
    reasons = [f"Missing OCX row: {rid}" for rid in missing]
    fields = ("fresh_input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    values = {f: [] for f in fields}
    models = {}
    for row in rows:
        usage = row.get("usage") if isinstance(row.get("usage"), dict) else {}
        reported = row.get("usageStatus") == "reported" and not row.get("_ambiguous")
        counters = [usage.get(k) for k in ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")]
        counters = [v if reported and type(v) is int and v >= 0 else None for v in counters]
        inp, out, cache, write = counters
        fresh = inp - cache - write if all(v is not None for v in (inp, cache, write)) else None
        if fresh is not None and fresh < 0:
            fresh = None
            reasons.append(f"Inconsistent OCX input/cache counters: {row.get('requestId')}")
        for field, value in zip(fields, (fresh, out, cache, write)):
            values[field].append(value)
            if value is None:
                reasons.append(f"Unknown/invalid OCX {field}: {row.get('requestId')}")
        model = row.get("model")
        if isinstance(model, str) and model:
            models[model] = models.get(model, 0) + 1
        else:
            reasons.append(f"Unknown actual OCX model: {row.get('requestId')}")
    count = len(expected) if expected is not None else len(rows)
    sums = {f: sum(values[f]) if not missing and all(v is not None for v in values[f]) else None for f in fields}
    sums.update(requests=count, expected_requests=count, matched_requests=len(rows),
                missing_in_log=len(missing), missing_request_ids=missing,
                known_subtotal={f: sum(v for v in values[f] if v is not None) for f in fields},
                models=dict(sorted(models.items())), complete=not reasons, reasons=sorted(set(reasons)))
    return sums


def union_seconds(intervals):
    total = 0.0
    previous_start = previous_end = None
    for start, end in sorted(intervals):
        if previous_end is None:
            previous_start, previous_end = start, end
        elif start <= previous_end:
            previous_end = max(previous_end, end)
        else:
            total += (previous_end - previous_start).total_seconds()
            previous_start, previous_end = start, end
    if previous_end is not None:
        total += (previous_end - previous_start).total_seconds()
    return total


def session_intervals(events, wall_end):
    grouped = {}
    for event in events:
        session, moment = event.get("session_id"), at(event.get("at"))
        if isinstance(session, str) and moment and event.get("event") in {"enter", "leave"}:
            host = event.get("host") if event.get("host") in {"claude", "codex"} else None
            grouped.setdefault((host, session), []).append((moment, event["event"]))
    result = {}
    for session, events_for_session in grouped.items():
        intervals, opened = [], None
        for moment, event in sorted(events_for_session):
            if event == "enter" and opened is None:
                opened = moment
            elif event == "leave" and opened is not None and moment >= opened:
                intervals.append((opened, moment))
                opened = None
        if opened is not None and wall_end is not None and opened <= wall_end:
            intervals.append((opened, wall_end))
        if any(event == "enter" for _, event in events_for_session):
            result[session] = intervals
    return result


def in_session_window(windows, session, moment, host=None):
    key = (host, session) if (host, session) in windows else (None, session)
    if key not in windows:
        return True
    return any(start <= moment <= end for start, end in windows[key])


def ocx_join(project, sessions, jobs, wall_start, wall_end, observations=None, session_windows=None,
             strict_identity=False):
    """Resolve deduplicated ownership globally, then select one canonical usage source."""
    orchestrator_paths = {project / f"{s}.jsonl" for s in sessions}
    session_windows = session_windows or {}
    # Session membership alone cannot correlate a subagent to this run. Only
    # canonical phase jobs prove the agent/run relationship; the orchestrator
    # is separately and explicitly scoped to its session's observation window.
    paths = sorted(orchestrator_paths | {job[1] for job in jobs})
    collected = {p: collect_requests(p) for p in paths if p.is_file()}
    # The same request in multiple transcript files is not independent billable work.
    owners = {}
    for path, (entries, _) in collected.items():
        for identifier in entries:
            owners.setdefault(identifier, set()).add(path)
    wanted = {i for i in owners if RE_OCX_ID.fullmatch(i)}
    window = (int(wall_start.timestamp() * 1000), int(wall_end.timestamp() * 1000)) if wall_start and wall_end and wall_end >= wall_start else None
    by_id, in_window = read_ocx_log(wanted, window)
    available = by_id is not None
    by_id, in_window = by_id or {}, in_window or {}
    rows_of = lambda ids: [by_id[i] for i in sorted(ids) if i in by_id]
    selected = {p["phase_id"]: [] for p, _, _, _ in jobs}
    blocked = {p["phase_id"]: [] for p, _, _, _ in jobs}
    buckets = {k: set() for k in ("in_phase", "in_run_outside_phases", "outside_run", "unknown_time", "ambiguous")}
    path_buckets = {}
    for path, (entries, errors) in collected.items():
        local = {k: set() for k in buckets}
        related = [j for j in jobs if j[1] == path]
        for identifier, entry in entries.items():
            stamp = entry["timestamp"]
            matches = [j for j in related if any(j[2] <= m <= j[3] for m in entry["timestamps"])]
            ambiguous = len(owners[identifier]) > 1 or len(matches) > 1
            if len(owners[identifier]) > 1:
                bucket = "ambiguous"
            elif entry["unknown_time"] or stamp is None:
                bucket = "unknown_time"
                if path in orchestrator_paths:
                    errors.append(f"Unknown orchestrator request time: {identifier}")
            elif (wall_start and stamp < wall_start) or (wall_end and stamp > wall_end):
                bucket = "outside_run"
            elif path in orchestrator_paths and not in_session_window(session_windows, path.stem, stamp, "claude"):
                bucket = "outside_run"
            elif ambiguous:
                bucket = "ambiguous"
            elif len(matches) == 1:
                bucket = "in_phase"
                selected[matches[0][0]["phase_id"]].append(entry)
            elif wall_start and wall_end and wall_start <= stamp <= wall_end:
                bucket = "in_run_outside_phases"
            else:
                bucket = "outside_run"
            local[bucket].add(identifier)
            buckets[bucket].add(identifier)
            if bucket in {"ambiguous", "unknown_time"}:
                for phase, _, _, _ in (matches or related):
                    blocked[phase["phase_id"]].append(f"{bucket} request: {identifier}")
        path_buckets[path] = local
        for phase, _, _, _ in related:
            blocked[phase["phase_id"]].extend(errors)
    for phase, path, _, _ in jobs:
        entries = selected[phase["phase_id"]]
        reasons = sorted(set(blocked[phase["phase_id"]]))
        if not entries:
            reasons.append("No observed requests in phase; absence is not proof of zero usage")
        usage, models, count, complete = transcript_sums(entries, bool(reasons))
        transcript = {"usage": usage, "models": models, "requests": count, "complete": complete,
                      "reasons": reasons or ([] if complete else ["Incomplete transcript usage/model counters"])}
        phase["transcript"] = transcript
        ids = {e["id"] for e in entries if RE_OCX_ID.fullmatch(e["id"])}
        sums = ocx_sums(rows_of(ids), ids)
        if len(ids) != count or reasons or not available:
            sums["complete"] = False
            sums["reasons"] += reasons + (["Some transcript requests have no OCX requestId"] if len(ids) != count else []) + ([] if available else ["OCX log unreadable"])
        normalized = {"input_tokens": sums["fresh_input_tokens"], **{f: sums[f] for f in USAGE_FIELDS if f != "input_tokens"}}
        sums["vs_transcript"] = {"requests_equal": count == len(ids), "transcript_output_tokens": usage["output_tokens"],
                                  "output_tokens_equal": (usage["output_tokens"] == sums["output_tokens"]
                                                          if usage["output_tokens"] is not None and sums["output_tokens"] is not None else None),
                                  "disagreements": {f: {"transcript": usage[f], "ocx": normalized[f]} for f in USAGE_FIELDS
                                                    if usage[f] is not None and normalized[f] is not None and usage[f] != normalized[f]}}
        ocx_models = sorted(sums["models"])
        if models and ocx_models and models != ocx_models:
            sums["vs_transcript"]["disagreements"]["models"] = {"transcript": models, "ocx": ocx_models}
        phase["ocx"] = sums
        ocx_partial = (available and not complete and count > 0 and len(ids) == count and
                       not sums["missing_request_ids"] and not reasons)
        choose_ocx = sums["complete"] or ocx_partial
        source = "ocx exact requestId join" if choose_ocx else "deduplicated transcript messages"
        phase.update(usage=normalized if choose_ocx else usage,
                     models=sorted(sums["models"]) if choose_ocx else models,
                     requests=count, usage_source=source, usage_complete=sums["complete"] or complete,
                     usage_reasons=[] if sums["complete"] else sums["reasons"],
                     correlation_complete=not reasons, accounting_complete=phase.get("event_valid", True) and not reasons and (sums["complete"] or complete))
        if not choose_ocx:
            phase["known_subtotals"] = transcript_subtotals(entries)
        if observations is not None:
            for entry in entries:
                if choose_ocx:
                    row = by_id[entry["id"]]
                    item = ocx_sums([row], [entry["id"]])
                    item_usage = {"input_tokens": item["fresh_input_tokens"],
                                  **{field: item[field] for field in USAGE_FIELDS if field != "input_tokens"}}
                    item_models = sorted(item["models"])
                else:
                    item_usage = {field: entry["usage"].get(field) for field in USAGE_FIELDS}
                    item_models = sorted(entry["models"])
                observations.append({"kind": "request", "host": "claude", "scope": "phase",
                                     "phase_id": phase["phase_id"], "session_id": phase.get("session_id"),
                                     "agent_id": phase.get("agent_id"), "request_id": entry["id"],
                                     "at": entry["timestamp"].isoformat() if entry["timestamp"] else None,
                                     "models": item_models, "usage": item_usage, "source": source})
        if entries:
            phase["model_breakdown"] = model_breakdown(entries, "ocx" if choose_ocx else "transcript", by_id)
    agents = {}
    for path, local in path_buckets.items():
        if not path.name.startswith("agent-"):
            continue
        own = set(collected[path][0]) & wanted
        label = path.parent.parent.name + "/" + path.stem.removeprefix("agent-")
        scoped = (local["in_phase"] | local["in_run_outside_phases"]) & own
        outside = local["in_run_outside_phases"] & own
        agents[label] = {"total": ocx_sums(rows_of(own), own), "transcript_wide_total": ocx_sums(rows_of(own), own),
                         "in_run": ocx_sums(rows_of(scoped), scoped),
                         "outside_recorded_phases": ocx_sums(rows_of(outside), outside),
                         "buckets": {k: len(v) for k, v in local.items()},
                         **{k: ocx_sums(rows_of(local[k] & own), local[k] & own) for k in ("outside_run", "unknown_time", "ambiguous")}}
    orchestrator_ids = set().union(*(local["in_run_outside_phases"] for p, local in path_buckets.items() if p in orchestrator_paths))
    if observations is not None:
        for path in sorted(orchestrator_paths & path_buckets.keys()):
            for identifier in sorted(path_buckets[path]["in_run_outside_phases"]):
                entry = collected[path][0][identifier]
                row = by_id.get(identifier)
                row_sums = ocx_sums([row], [identifier]) if row else None
                if row_sums and row_sums["complete"]:
                    usage = {"input_tokens": row_sums["fresh_input_tokens"],
                             **{field: row_sums[field] for field in USAGE_FIELDS if field != "input_tokens"}}
                    models = sorted(row_sums["models"])
                    source = "ocx exact requestId join"
                else:
                    usage = {field: entry["usage"].get(field) for field in USAGE_FIELDS}
                    models = sorted(entry["models"])
                    source = "deduplicated transcript messages"
                observations.append({"kind": "request", "host": "claude", "scope": "orchestrator",
                                     "session_id": path.stem, "request_id": identifier,
                                     "at": entry["timestamp"].isoformat() if entry["timestamp"] else None,
                                     "models": models, "usage": usage, "source": source})
    orchestrator_ids &= wanted
    orchestrator = ocx_sums(rows_of(orchestrator_ids), orchestrator_ids)
    ocx_orchestrator = dict(orchestrator)
    transcript_entries = [collected[path][0][identifier]
                          for path in sorted(orchestrator_paths & path_buckets.keys())
                          for identifier in sorted(path_buckets[path]["in_run_outside_phases"])]
    if session_windows:
        relevant_sessions = {path.stem for path in orchestrator_paths
                             if ("claude", path.stem) in session_windows or (None, path.stem) in session_windows}
    else:
        relevant_sessions = set(sessions)
    if transcript_entries and (not orchestrator_ids or len(orchestrator_ids) != len(transcript_entries)
                               or not orchestrator["complete"]):
        usage, models, count, complete = transcript_sums(transcript_entries)
        orchestrator = {"fresh_input_tokens": usage["input_tokens"],
                        **{field: usage[field] for field in USAGE_FIELDS if field != "input_tokens"},
                        "requests": count, "models": models, "complete": complete,
                        "reasons": [] if complete else ["Incomplete orchestrator transcript usage or models"],
                        "known_subtotals": transcript_subtotals(transcript_entries),
                        "usage_source": "deduplicated transcript messages"}
    elif not orchestrator_ids:
        orchestrator.update({field: None for field in ("fresh_input_tokens", "output_tokens",
                                                        "cache_read_input_tokens", "cache_creation_input_tokens")})
        orchestrator.update(requests=None, complete=False,
                            reasons=["No correlated orchestrator requests observed in the window"])
    elif orchestrator.get("complete"):
        orchestrator["usage_source"] = "ocx exact requestId join"
    if transcript_entries and orchestrator_ids and len(orchestrator_ids) == len(transcript_entries):
        transcript_usage, transcript_models, _, _ = transcript_sums(transcript_entries)
        normalized_ocx = {"input_tokens": ocx_orchestrator.get("fresh_input_tokens"),
                          **{field: ocx_orchestrator.get(field) for field in USAGE_FIELDS if field != "input_tokens"}}
        disagreements = {field: {"transcript": transcript_usage[field], "ocx": normalized_ocx[field]}
                         for field in USAGE_FIELDS if transcript_usage[field] is not None
                         and normalized_ocx[field] is not None and transcript_usage[field] != normalized_ocx[field]}
        ocx_models = sorted(ocx_orchestrator.get("models") or {})
        if transcript_models and ocx_models and transcript_models != ocx_models:
            disagreements["models"] = {"transcript": transcript_models, "ocx": ocx_models}
        if disagreements:
            orchestrator["source_comparison"] = {"disagreements": disagreements}
    missing_sessions = [session for session in relevant_sessions if project / f"{session}.jsonl" not in collected]
    if strict_identity and missing_sessions and type(orchestrator.get("requests")) is int:
        orchestrator["known_requests"] = orchestrator["requests"]
        orchestrator["requests"] = None
        orchestrator["complete"] = False
        orchestrator.setdefault("reasons", []).append("Missing Claude sessions: " + ", ".join(sorted(missing_sessions)))
    root_errors = sorted({reason for path in orchestrator_paths if path in collected
                          for reason in collected[path][1]})
    if root_errors:
        orchestrator["complete"] = False
        orchestrator.setdefault("reasons", []).extend(root_errors)
    stray = {i: row for i, row in in_window.items() if i not in wanted}
    other, uncorrelated = {}, {}
    for path in list(project.glob("*.jsonl")) + list(project.glob("*/subagents/agent-*.jsonl")):
        if path in collected:
            continue
        hits = set(transcript_requests(path)) & set(stray)
        if hits:
            label = path.stem if path.parent == project else path.parent.parent.name
            target = uncorrelated if path.parent != project and label in sessions else other
            key = label + "/" + path.stem.removeprefix("agent-") if target is uncorrelated else label
            target.setdefault(key, set()).update(hits)
    ownership = {}
    for group, sessions_by_name in (("other", other), ("uncorrelated", uncorrelated)):
        for name, ids in sessions_by_name.items():
            for identifier in ids:
                ownership.setdefault(identifier, set()).add((group, name))
    conflicts = {identifier for identifier, owners in ownership.items() if len(owners) > 1}
    buckets["ambiguous"].update(conflicts)
    for sessions_by_name in (other, uncorrelated):
        for name in list(sessions_by_name):
            sessions_by_name[name].difference_update(conflicts)
            if not sessions_by_name[name]:
                del sessions_by_name[name]
    other_ids = set().union(*other.values(), *uncorrelated.values())
    unattributed = [row for i, row in stray.items() if i not in other_ids and i not in conflicts]
    conversations = {r.get("conversationId") for r in rows_of(wanted) if r.get("conversationId")}
    return {"available": available, "reason": None if available else f"ocx usage log unreadable: {OCX_LOG}",
            "source": str(OCX_LOG), "join": "transcript requestId == ocx requestId (exact)",
            "agents": agents, "orchestrator": orchestrator,
            "coverage": {k: {"requests": len(v), "request_ids": sorted(v)} for k, v in buckets.items()},
            "other_sessions_in_window": {o: ocx_sums([stray[i] for i in ids], ids) for o, ids in other.items()},
            "uncorrelated_agents_in_window": {o: ocx_sums([stray[i] for i in ids], ids) for o, ids in uncorrelated.items()},
            "unattributed_in_window": {**ocx_sums(unattributed), "sharing_conversation_with_run": sum(r.get("conversationId") in conversations for r in unattributed),
                                       "note": "Not added to run totals; conversationId is not proof"},
            "notes": [f"{len(buckets['in_run_outside_phases'])} requests inside observation window outside recorded phases"],
            "scope": "agent total is transcript-wide; in_run and outside_recorded_phases are window-scoped"}

CODEX_SESSION_ROOTS = (Path.home() / ".codex" / "sessions", Path.home() / ".codex-personal" / "sessions")
CODEX_ARCHIVED_ROOT = Path.home() / ".codex-personal" / "archived_sessions"
_codex_spec = importlib.util.spec_from_file_location("ship_codex_accounting", Path(__file__).with_name("codex_accounting.py"))
_codex = importlib.util.module_from_spec(_codex_spec)
_codex_spec.loader.exec_module(_codex)
CODEX_ENV = _codex.CODEX_ENV
codex_roots = _codex.codex_roots
codex_candidate_files = _codex.codex_candidate_files
codex_usage_sums = _codex.codex_usage_sums
codex_parent_cumulative = _codex.codex_parent_cumulative
codex_earliest_batch_max = _codex.codex_earliest_batch_max
codex_thread_baseline = _codex.codex_thread_baseline
codex_thread_stream = _codex.codex_thread_stream
codex_model_at = _codex.codex_model_at
codex_observation_id = _codex.codex_observation_id


def codex_session_meta(path):
    return _codex.codex_session_meta(path, records)


def build_codex_index(wall_start, wall_end):
    return _codex.build_codex_index(wall_start, wall_end, records=records, at=at, roots=codex_roots)


def codex_resolve_tool_call(path, tool_use_id):
    return _codex.codex_resolve_tool_call(path, tool_use_id, records=records)


def codex_join(project, phases, wall_start, wall_end, meta, tool_use_by_phase=None, workspace=None,
               observations=None, session_windows=None):
    return _codex.codex_join(project, phases, wall_start, wall_end, meta, tool_use_by_phase, workspace,
                             observations, session_windows, records=records, at=at, roots=codex_roots,
                             in_session_window=in_session_window, model_breakdown=model_breakdown,
                             transcript_subtotals=transcript_subtotals)


def seal_audit(seals, run_dir=None):
    """Read-only audit, keeping missing, unreadable, malformed and mismatched distinct."""
    result = {"reference_count": len(seals) if isinstance(seals, dict) else 0,
              "missing": [], "unreadable": [], "hash_mismatch": [], "malformed": []}
    if not isinstance(seals, dict) or not seals:
        result["malformed"].append({"path": None, "reason": "Missing or malformed seal map"})
    else:
        for path, expected in seals.items():
            item = {"path": path, "expected_sha256": expected, "actual_sha256": None}
            if not isinstance(path, str) or not Path(path).is_absolute() or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                result["malformed"].append(item)
                continue
            try:
                candidate = Path(path)
                if run_dir is not None and _run_io.local_path(candidate, run_dir) is not None:
                    content = _run_io.read_bytes(candidate, run_dir)
                else:
                    content = candidate.read_bytes()
                item["actual_sha256"] = hashlib.sha256(content).hexdigest()
            except FileNotFoundError:
                result["missing"].append(item)
            except (OSError, ValueError) as exc:
                result["unreadable"].append({**item, "reason": type(exc).__name__})
            else:
                if item["actual_sha256"] != expected:
                    result["hash_mismatch"].append(item)
    result["intact"] = not any(result[k] for k in ("missing", "unreadable", "hash_mismatch", "malformed"))
    return result


def phase_inputs(path, *, reader=None):
    """Only recognized unversioned CLI inputs are excluded, not an entire prefix."""
    value = (reader or read)(path)
    suffix = "-start.json" if path.name.endswith("-start.json") else "-end.json"
    return (isinstance(value, dict) and path.name.startswith("in-") and
            value.get("schema_version") is None and value.get("event") in {"phase-start", "phase-end"} and
            isinstance(value.get("phase_id"), str) and path.name != value["phase_id"] + suffix and
            isinstance(value.get("run_id"), str) and isinstance(value.get("workflow"), str))


_usage_spec = importlib.util.spec_from_file_location("ship_usage_merge", Path(__file__).with_name("usage_merge.py"))
_usage_merge = importlib.util.module_from_spec(_usage_spec)
_usage_spec.loader.exec_module(_usage_merge)


def saved_observations(run_dir, run_id):
    return _usage_merge.saved_observations(run_dir, run_id, read=lambda path: read_run(path, run_dir))


def mixed_host_join(project, phases, jobs, wall_start, wall_end, meta, calls, workspace, observations, windows,
                    claude_sessions, codex_sessions, codex_phase_ids):
    """Account independently attributed phases when a run changes hosts."""
    claude_jobs = [job for job in jobs if job[0]["phase_id"] not in codex_phase_ids]
    claude = ocx_join(project, claude_sessions, claude_jobs, wall_start, wall_end, observations, windows,
                      strict_identity=meta.get("usage_schema_version") == 1)
    codex_phases = [copy.deepcopy(phase) for phase in phases if phase["phase_id"] in codex_phase_ids]
    for phase in codex_phases:
        phase.update(usage={field: None for field in USAGE_FIELDS}, models=[], requests=None,
                     usage_source=None, usage_complete=False, correlation_complete=False,
                     accounting_complete=False, usage_reasons=[])
    codex_meta = {**meta, "session_ids": codex_sessions, "session_id": ""}
    codex = codex_join(project, codex_phases, wall_start, wall_end, codex_meta, calls, workspace, observations, windows)
    codex_results = {phase["phase_id"]: phase for phase in codex_phases}
    for phase in phases:
        if phase["phase_id"] in codex_results:
            phase.update(codex_results[phase["phase_id"]])
    coverage = {}
    for bucket in set(claude["coverage"]) | set(codex["coverage"]):
        identifiers = [host + ":" + identifier for host, source in (("claude", claude), ("codex", codex))
                       for identifier in source["coverage"].get(bucket, {}).get("request_ids", [])]
        coverage[bucket] = {"requests": len(identifiers), "request_ids": sorted(identifiers)}
    parts = [source.get("orchestrator") for source in (claude, codex)]
    known = [part for part in parts if isinstance(part, dict)]
    if known:
        counts_known = len(known) == len(parts) and all(type(part.get("requests")) is int for part in known)
        known_requests = sum(part.get("requests") for part in known if type(part.get("requests")) is int)
        combined = {"requests": known_requests,
                    "models": sorted({model for part in known for model in (part.get("models") or [])}),
                    "complete": len(known) == len(parts) and all(part.get("complete") for part in known),
                    "reasons": sorted({reason for part in known for reason in part.get("reasons", [])}),
                    "usage_source": "mixed Claude and Codex measurements",
                    "roots": [root for part in known for root in part.get("roots", [])]}
        if not counts_known:
            combined["requests"] = None
            combined["known_requests"] = known_requests
        if len(known) != len(parts):
            combined["reasons"].append("Orchestrator usage unavailable for one host")
            combined["complete"] = False
        if any(type(part.get("requests")) is not int for part in known):
            combined["reasons"].append("Orchestrator request count unavailable for one host")
            combined["complete"] = False
        combined["known_subtotals"] = {}
        for field in USAGE_FIELDS:
            values = [(part.get("fresh_input_tokens") if field == "input_tokens" and "fresh_input_tokens" in part
                       else part.get(field)) for part in known]
            combined[field] = sum(values) if len(values) == len(parts) and all(type(value) is int for value in values) else None
            combined["known_subtotals"][field] = {
                "tokens": sum(value for value in values if type(value) is int),
                "known_requests": sum(part.get("requests") or 0 for part, value in zip(known, values)
                                      if type(value) is int),
                "observed_requests": combined["requests"] if counts_known else known_requests,
            }
        orchestrator = combined
    else:
        orchestrator = None
    available = bool(claude.get("available") or codex.get("available") or claude_jobs
                     or any((project / f"{session}.jsonl").is_file() for session in claude_sessions))
    result = {"available": available,
              "reason": None if available else "Both host sources unavailable",
              "source": "Claude transcripts and Codex rollouts", "join": "mixed host attribution",
              "coverage": coverage, "orchestrator": orchestrator,
              "notes": claude.get("notes", []) + codex.get("notes", []),
              "scope": "separate host request observations within the run window"}
    for field in ("agents", "other_sessions_in_window", "uncorrelated_agents_in_window"):
        result[field] = {host + ":" + key: value for host, source in (("claude", claude), ("codex", codex))
                         for key, value in source.get(field, {}).items()}
    result["unattributed_in_window"] = claude.get("unattributed_in_window", {})
    return result


def merged_phase_requests(items, phase):
    return _usage_merge.merged_phase_requests(items, phase, at=at)


distinct_local_requests = _usage_merge.distinct_local_requests


def apply_saved_usage(run_dir, run_id, phases, live, window_start, window_end, local_requests=(), session_windows=None):
    return _usage_merge.apply_saved_usage(run_dir, run_id, phases, live, window_start, window_end, local_requests,
                                         session_windows, read=lambda path: read_run(path, run_dir), at=at,
                                         in_session_window=in_session_window)


def analyze(run_dir, project, session_override=None, workspace=None, observations=None, observation_until=None,
            usage_only=False, calculate_cost=True):
    run_dir = Path(run_dir).resolve()
    def run_read(path):
        return read_run(path, run_dir)

    meta = run_read(run_dir / "run.json") or {}
    run_id = meta.get("run_id", run_dir.name)
    contract = run_read(run_dir / "contract.json") or {}
    directory = run_dir / "telemetry"
    if contract.get("schema_version") != 2:
        if (meta.get("schema_version") != 2 or meta.get("usage_schema_version") != 1
                or meta.get("workflow") not in {"ship", "fix"} or not isinstance(meta.get("repos"), list)):
            return None
        contract = {"schema_version": 2, "workflow": meta["workflow"], "repos": meta["repos"]}
    warnings, phases, intervals = [], [], []
    observed_ends = []
    ocx_jobs = []
    tool_use_by_phase = {}
    sessions = [session_override] if session_override else (meta.get("session_ids") or [meta.get("session_id")])
    sessions = [s for s in sessions if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9_-]+", s)]
    saved_items, _ = saved_observations(run_dir, run_id)
    session_events = [item for item in saved_items if item.get("kind") == "session"]
    session_observations = [item for item in saved_items if item.get("kind") == "session_observation"]
    for event in session_events:
        if event.get("reason"):
            warnings.append(f"Orchestrator session {event.get('event')}: {event['reason']}")
    if not session_override:
        for event in session_events:
            session = event.get("session_id")
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session) and session not in sessions:
                sessions.append(session)
        for binding in saved_items:
            session = binding.get("session_id") if binding.get("kind") == "phase_binding" else None
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session) and session not in sessions:
                sessions.append(session)
    starts = [p for p in directory.glob("*-start.json") if not phase_inputs(p, reader=run_read)]
    if not session_override:
        for path in starts:
            boundary = run_read(path)
            if not isinstance(boundary, dict) or boundary.get("run_id") != run_id or boundary.get("workflow") != contract.get("workflow"):
                continue
            session = boundary.get("session_id")
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session) and session not in sessions:
                sessions.append(session)
    event_errors = []
    completion = run_read(run_dir / "completion.json") or {}
    declared_start, declared_end = at(meta.get("started_at")), at(completion.get("at"))
    for path in sorted(starts, key=lambda p: p.name):
        try:
            start_bytes = _run_io.read_bytes(path, run_dir)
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
    for path in directory.glob("*-end.json"):
        if phase_inputs(path, reader=run_read):
            continue
        value = run_read(path)
        if not isinstance(value, dict) or path.name != str(value.get("phase_id")) + "-end.json":
            event_errors.append(f"Malformed/noncanonical phase end: {path.name}")
        if not path.with_name(path.name.removesuffix("-end.json") + "-start.json").is_file():
            event_errors.append(f"Orphan phase end: {path.name}")
    if not starts:
        event_errors.append("Versioned run has no phase telemetry")
    warnings.extend(event_errors)
    phases.sort(key=lambda p: (p["start_at"] or "", p["phase_id"]))
    llm_phases = [p for p in phases if p["phase"] in AGENT_PHASES]
    wall_start = declared_start or min((x[0] for x in intervals), default=None)
    state_times = [at((run_read(path) or {}).get("at")) for path in run_dir.glob("**/state-*.json")]
    phase_times = [at(p.get(key)) for p in phases for key in ("start_at", "end_at")]
    session_times = [at(item.get("at")) for item in session_events + session_observations]
    open_ids = {phase["phase_id"] for phase in phases if phase.get("end_at") is None}
    session_times.extend(at(item.get("observation_end_at")) for item in saved_items
                         if item.get("kind") == "phase_measurement" and item.get("phase_id") in open_ids)
    observed_times = [value for value in observed_ends + state_times + phase_times + session_times if value is not None]
    if not declared_end and any(phase.get("observation_end_at") for phase in phases):
        observed_times.append(observation_until)
    wall_end = at(completion.get("at")) or max(observed_times, default=None)
    elapsed = (wall_end - wall_start).total_seconds() if wall_start and wall_end and wall_end >= wall_start else None
    covered = union_seconds(intervals)
    summed = sum(p["duration_seconds"] or 0 for p in phases)
    repo_status = {}
    repos = contract.get("repos", [])
    if not isinstance(repos, list):
        warnings.append("Invalid repository list in contract")
        repos = []
    for repo in repos:
        if not isinstance(repo, str) or not repo or Path(repo).name != repo or repo in {".", ".."}:
            warnings.append("Invalid repository identity in contract")
            continue
        states = []
        for path in (run_dir / repo).glob("state-*.json"):
            match = re.fullmatch(r"state-(\d+)\.json", path.name)
            item = run_read(path)
            if match and isinstance(item, dict):
                states.append((int(match[1]), item))
        latest = max(states, default=(0, {}))[1]
        audit = ({"intact": False} if usage_only else seal_audit(latest.get("artifact_hashes"), run_dir))
        intact = audit["intact"]
        repo_status[repo] = {"status": latest.get("status"), "recorded_status": latest.get("status"),
                            "recorded_goals_verified": latest.get("status") == "verified",
                            "recorded_review_clean": latest.get("status") in {"reviewed", "gates-passed", "verified"} and not latest.get("review_acceptance_path") and not latest.get("deferred_finding_ids"),
                            "artifacts_intact": intact, "seal_audit": audit,
                            "goals_verified": intact and latest.get("status") == "verified",
                            "review_clean": intact and latest.get("status") in {"reviewed", "gates-passed", "verified"} and not latest.get("review_acceptance_path") and not latest.get("deferred_finding_ids")}
    completion_audit = ({"intact": False} if usage_only else seal_audit(completion.get("artifact_hashes"), run_dir))
    completion_valid = completion_audit["intact"] and completion.get("run_id") == run_id and completion.get("status") == "completed"
    if completion and not completion_valid:
        warnings.append("Completion certificate missing or altered artifacts")
    local_requests = observations if observations is not None else []
    windows = session_intervals(session_events, wall_end)
    host_sessions = {host: set() for host in ("claude", "codex")}
    phase_hosts = {}
    for item in saved_items:
        host, session = item.get("host"), item.get("session_id")
        if host not in host_sessions:
            continue
        if isinstance(session, str) and session:
            host_sessions[host].add(session)
        if item.get("kind") == "phase_binding" and isinstance(item.get("phase_id"), str):
            phase_hosts.setdefault(item["phase_id"], set()).add(host)
    mixed = bool(not session_override and host_sessions["claude"] and host_sessions["codex"])
    if mixed:
        conflicted = {phase for phase, hosts in phase_hosts.items() if len(hosts) > 1}
        ocx_jobs = [job for job in ocx_jobs if job[0]["phase_id"] not in conflicted]
        for phase in phases:
            if phase["phase_id"] in conflicted:
                phase.update(usage={field: None for field in USAGE_FIELDS}, models=[], requests=None,
                             usage_source=None, usage_complete=False, correlation_complete=False,
                             accounting_complete=False, usage_reasons=["Conflicting host identities for phase"])
        codex_ids = {phase["phase_id"] for phase in phases
                     if phase_hosts.get(phase["phase_id"]) == {"codex"}
                     or (phase["phase_id"] not in phase_hosts and phase.get("session_id") in host_sessions["codex"]
                         and phase.get("session_id") not in host_sessions["claude"])}
        ocx = mixed_host_join(project, phases, ocx_jobs, wall_start, wall_end, meta, tool_use_by_phase,
                              workspace, local_requests, windows, sorted(host_sessions["claude"]),
                              sorted(host_sessions["codex"]), codex_ids)
    elif not ocx_jobs and not any((project / f"{session}.jsonl").is_file() for session in sessions):
        ocx = codex_join(project, phases, wall_start, wall_end, meta, tool_use_by_phase, workspace, local_requests, windows)
    else:
        ocx = ocx_join(project, sessions, ocx_jobs, wall_start, wall_end, local_requests, windows,
                       strict_identity=meta.get("usage_schema_version") == 1)
    for phase in llm_phases:
        if phase.get("observation_end_at"):
            phase["usage_complete"] = False
            phase["accounting_complete"] = False
            phase["usage_reasons"] = sorted(set(phase.get("usage_reasons", [])) | {"Phase is still open"})
    if observations is None and not session_override:
        warnings.extend(apply_saved_usage(run_dir, run_id, phases, ocx, wall_start, wall_end, local_requests, windows))
    for phase in llm_phases:
        if not phase.get("correlation_complete"):
            warnings.append(f"Usage unavailable or ambiguous: {phase['phase_id']}")
    totals = {f: sum(p["usage"][f] for p in llm_phases) if llm_phases and all(p["usage"][f] is not None for p in llm_phases) else None for f in USAGE_FIELDS}
    event_complete = bool(phases) and not event_errors
    correlation_complete = bool(llm_phases) and all(p["correlation_complete"] for p in llm_phases)
    usage_complete = bool(llm_phases) and all(p["usage_complete"] for p in llm_phases)
    coverage = ocx["coverage"]
    coverage_reasons = [f"{coverage[k]['requests']} {k} requests" for k in ("in_run_outside_phases", "unknown_time", "ambiguous") if coverage[k]["requests"]]
    known_phase_requests = sum(phase.get("requests") or 0 for phase in llm_phases)
    if known_phase_requests > coverage.get("in_phase", {}).get("requests", 0):
        coverage_reasons.append("Coverage snapshot omits retained phase requests")
    orchestrator_requests = (ocx.get("orchestrator") or {}).get("requests") or 0
    if orchestrator_requests > coverage.get("in_run_outside_phases", {}).get("requests", 0):
        coverage_reasons.append("Coverage snapshot omits retained orchestrator requests")
    if not at(completion.get("at")):
        coverage_reasons.append("Run end unknown; only a bounded observation window is available")
    completeness = {
        "events": {"complete": event_complete, "reasons": event_errors},
        "correlation": {"complete": correlation_complete, "reasons": [p["phase_id"] for p in llm_phases if not p["correlation_complete"]]},
        "usage": {"complete": usage_complete, "reasons": [p["phase_id"] for p in llm_phases if not p["usage_complete"]]},
        "coverage": {"complete": False, "reasons": coverage_reasons + ["Recorded-phase accounting does not prove the whole API bill"]}}
    wall_end_known = at(completion.get("at")) is not None
    if not usage_only and calculate_cost:
        spec = importlib.util.spec_from_file_location("ship_pricing", Path(__file__).with_name("pricing.py"))
        pricing = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pricing)
        rates = pricing.rates_for(workspace or run_dir.parents[2])
        saved_for_cost = [] if session_override else saved_items
        retained, _ = distinct_local_requests(saved_for_cost, local_requests)
        requests = [item for item in [*saved_for_cost, *retained] if item.get("kind") == "request"]
        owners = {}
        for item in requests:
            key = (item.get("host"), item.get("request_id"))
            owner = (item.get("scope"), item.get("phase_id") if item.get("scope") == "phase" else None)
            owners.setdefault(key, set()).add(owner)
        def requests_for(scope, phase_id):
            unique = {}
            phase = next((item for item in phases if item.get("phase_id") == phase_id), {})
            first = at(phase.get("start_at")) if scope == "phase" else wall_start
            last = at(phase.get("end_at") or phase.get("observation_end_at")) if scope == "phase" else wall_end
            for item in requests:
                if item.get("scope") != scope or (scope == "phase" and item.get("phase_id") != phase_id):
                    continue
                moment = at(item.get("at"))
                if not moment or not first or not last or not first <= moment <= last:
                    continue
                if scope == "orchestrator" and not in_session_window(windows, item.get("session_id"), moment, item.get("host")):
                    continue
                key = (item.get("host"), item.get("request_id"))
                if key[0] and key[1] and len(owners[key]) == 1:
                    unique.setdefault(key, item)
            return list(unique.values())
        for phase in llm_phases:
            phase_requests = requests_for("phase", phase["phase_id"])
            phase["cost"] = pricing.calculate(phase_requests, phase.get("requests"), phase.get("usage_complete") and phase.get("correlation_complete"), rates)
            for part in phase.get("model_breakdown") or []:
                items = [item for item in phase_requests if item.get("models") == [part.get("model")]]
                part["cost"] = pricing.calculate(items, part.get("requests"), phase["cost"]["complete"], rates)
        orchestrator = ocx.get("orchestrator")
        if isinstance(orchestrator, dict):
            orchestrator_requests = requests_for("orchestrator", None)
            orchestrator["cost"] = pricing.calculate(orchestrator_requests, orchestrator.get("requests"), orchestrator.get("complete"), rates)
            for part in orchestrator.get("model_breakdown") or []:
                items = [item for item in orchestrator_requests if item.get("models") == [part.get("model")]]
                part["cost"] = pricing.calculate(items, part.get("requests"), orchestrator["cost"]["complete"], rates)
        costs = [phase["cost"] for phase in llm_phases]
        known = [cost["known_usd"] for cost in costs if cost["known_usd"] is not None]
        phase_cost = {"estimated_usd": sum(cost["estimated_usd"] for cost in costs) if costs and all(cost["complete"] for cost in costs) else None,
                      "known_usd": sum(known) if known else None, "priced_requests": sum(cost["priced_requests"] for cost in costs),
                      "complete": bool(costs and all(cost["complete"] for cost in costs)), "reasons": sorted({reason for cost in costs for reason in cost["reasons"]})}
        combined_costs = [phase_cost, (orchestrator or {}).get("cost") or {}]
        combined_known = [cost["known_usd"] for cost in combined_costs if cost.get("known_usd") is not None]
        total_cost = {"estimated_usd": sum(cost["estimated_usd"] for cost in combined_costs) if all(cost.get("complete") for cost in combined_costs) else None,
                      "known_usd": sum(combined_known) if combined_known else None,
                      "priced_requests": sum(cost.get("priced_requests", 0) for cost in combined_costs),
                      "complete": all(cost.get("complete", False) for cost in combined_costs),
                      "reasons": sorted({reason for cost in combined_costs for reason in cost.get("reasons", [])})}
    else:
        phase_cost = None
        total_cost = None
    repo_groups, slice_groups = {}, {}
    for phase in llm_phases:
        repo, slice_id = phase.get("repo"), phase.get("slice_id")
        if isinstance(repo, str) and repo:
            repo_groups.setdefault(repo, []).append(phase)
            if isinstance(slice_id, str) and slice_id:
                slice_groups.setdefault((repo, slice_id), []).append(phase)

    def aggregate(items):
        costs = [item.get("cost") or {} for item in items]
        known = [cost["known_usd"] for cost in costs if cost.get("known_usd") is not None]
        complete = bool(costs) and all(cost.get("complete") for cost in costs)
        return {"usage": {field: sum(item["usage"][field] for item in items)
                          if all(item.get("usage_complete") and item["usage"].get(field) is not None for item in items) else None
                          for field in USAGE_FIELDS},
                "usage_complete": all(item.get("usage_complete") for item in items),
                "cost": {"estimated_usd": sum(cost["estimated_usd"] for cost in costs) if complete else None,
                         "known_usd": sum(known) if known else None, "complete": complete,
                         "priced_requests": sum(cost.get("priced_requests", 0) for cost in costs),
                         "reasons": sorted({reason for cost in costs for reason in cost.get("reasons", [])})}}

    repositories = [{"repo": repo, **aggregate(items)} for repo, items in sorted(repo_groups.items())]
    slices = [{"repo": repo, "slice_id": slice_id, **aggregate(items)}
              for (repo, slice_id), items in sorted(slice_groups.items())]
    return {
        "ocx": ocx,
        "source": "versioned run phase events", "phases": phases, "repositories": repositories, "slices": slices, "usage": totals, "cost": phase_cost, "total_cost": total_cost,
        "accounting_complete": event_complete and correlation_complete and usage_complete,
        "completeness": completeness, "coverage": coverage,
        "window": {"start": wall_start.isoformat() if wall_start else None,
                   "end": wall_end.isoformat() if wall_end else None, "complete": wall_end_known,
                   "kind": "completed-run" if wall_end_known else "bounded-observation"},
        "recorded_completion": {"status": completion.get("status"), "at": completion.get("at")},
        "integrity": {"completion": completion_audit},
        "accounting_scope": "recorded agent phases; orchestrator usage is separately scoped to the observation window",
        "run_accounting_complete": False,
        "run_completed": completion_valid, "repo_status": repo_status,
        "timing": {"elapsed_seconds": elapsed if wall_end_known else None,
                   "observation_seconds": elapsed, "elapsed_complete": wall_end_known,
                   "envelope_sum_seconds": sum(p["duration_seconds"] or 0 for p in llm_phases),
                   "agent_service_semantics": "dispatch-to-result envelopes, not pure model execution",
                   "agent_service_seconds": sum(p["duration_seconds"] or 0 for p in llm_phases),
                   "gate_seconds": sum(p["duration_seconds"] or 0 for p in phases if p["phase"] in {"gates", "pre-review"}),
                   "user_wait_seconds": sum(p["duration_seconds"] or 0 for p in phases if p["phase"] == "checkpoint-wait"),
                   "covered_seconds": covered, "overlap_seconds": max(0, summed - covered),
                   "unclassified_seconds": max(0, elapsed - covered) if elapsed is not None else None},
        "warnings": warnings,
    }
