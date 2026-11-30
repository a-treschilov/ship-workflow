"""Read-only, run-scoped phase accounting. Unknown usage is never a zero estimate."""

from datetime import datetime, timedelta, timezone
import copy
from collections import Counter
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re

USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
AGENT_PHASES = {"implement", "review-fix", "gate-fix", "review", "checker", "slicer"}


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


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


def codex_candidate_files(wall_start, wall_end):
    """Rollout files inside the run window (date dirs for dated roots; flat roots unfiltered)."""
    dated, flat = codex_roots()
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
        upper = (wall_end if wall_end else datetime.now(timezone.utc))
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


def codex_session_meta(path):
    """First session_meta payload of a rollout file; None if absent/malformed."""
    for record in records(path):
        if isinstance(record, dict) and record.get("type") == "session_meta":
            payload = record.get("payload")
            return payload if isinstance(payload, dict) else None
    return None


def build_codex_index(wall_start, wall_end):
    """One streaming pass: thread metadata, per-request token_count events, and turn contexts."""
    threads = []
    for path in codex_candidate_files(wall_start, wall_end):
        meta = codex_session_meta(path)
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
                if moment and type(window) is int and window > 0 and type(used) is int and 0 <= used <= window:
                    context_samples.append({"at": moment.isoformat(), "input_tokens": used, "window_tokens": window})
                token_events.append((at(record.get("timestamp")),
                                     last if isinstance(last, dict) else None, total))
        threads.append({"path": path, "thread_id": thread_id, "session_id": meta.get("session_id"),
                        "parent_thread_id": meta.get("parent_thread_id"),
                        "forked_from_id": meta.get("forked_from_id"),
                        "history_mode": meta.get("history_mode"), "agent_path": meta.get("agent_path"),
                        "cwd": meta.get("cwd"), "thread_source": meta.get("thread_source"), "start": start,
                        "token_events": token_events, "turn_contexts": turn_contexts, "context_samples": context_samples})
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
    sums = {f: sum(values[f]) if values[f] and all(v is not None for v in values[f]) else None for f in USAGE_FIELDS}
    complete = all(v is not None for v in sums.values()) and not reasons
    return sums, sorted(models), len(rows), complete, sorted(set(reasons))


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
    timed = [(ts, total.get("total_tokens")) for ts, _last, total in events
             if ts is not None and type(total.get("total_tokens")) is int and total["total_tokens"] >= 0]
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
            return None, f"No parent rollout {parent_id!r} and no cumulative token_count to derive a fork baseline"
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
    reason = None if equal else f"Per-request total {per_request if valid else 'unknown'} != cumulative delta {cumulative_delta}"
    if not equal:
        reasons.append(reason)
    return {"baseline": baseline, "real": real, "reasons": reasons,
            "crosscheck": {"available": True, "equal": equal,
                           "per_request_total": per_request if valid else None,
                           "cumulative_delta": cumulative_delta, "baseline": baseline,
                           "reason": reason}}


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


def codex_resolve_tool_call(path, tool_use_id):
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


def codex_join(project, phases, wall_start, wall_end, meta, tool_use_by_phase=None, workspace=None,
               observations=None, session_windows=None):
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
    threads = build_codex_index(wall_start, wall_end)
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
    declared_roots = [t for t in all_roots
                      if t["thread_id"] in declared or t.get("session_id") in declared]
    matched_declared = {session for session in declared
                        if any(root["thread_id"] == session or root.get("session_id") == session
                               for root in declared_roots)}
    relevant_declared = {session for session in declared
                         if not session_windows or ("codex", session) in session_windows or (None, session) in session_windows}
    missing_declared = sorted(relevant_declared - matched_declared)
    notes = []
    if declared and not declared_roots:
        notes.append("No Codex root conversation matches declared session ids in run window")
    phase_rows = {}
    strict_identity = meta.get("usage_schema_version") == 1
    call_counts = Counter((phase.get("session_id"), tool_use_by_phase.get(phase["phase_id"]))
                          for phase in phases if tool_use_by_phase.get(phase["phase_id"]))
    ambiguous_calls = {identity for identity, count in call_counts.items() if count > 1}
    unknown_session_calls = {call for session, call in call_counts if not session}
    global_call_counts = Counter(tool_use_by_phase.get(phase["phase_id"]) for phase in phases
                                 if tool_use_by_phase.get(phase["phase_id"]))
    for phase in [p for p in phases if p["phase"] in AGENT_PHASES]:
        aid = phase.get("agent_id")
        session_id = phase.get("session_id")
        session_id = session_id if isinstance(session_id, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session_id) else ""
        subtrees = all_subtrees
        if session_id:
            matched = [r for r in all_roots
                       if r["thread_id"] == session_id or r.get("session_id") == session_id]
            if len(matched) == 1:
                subtrees = {matched[0]["thread_id"]: all_subtrees[matched[0]["thread_id"]]}
            elif len(matched) > 1:
                phase["usage_reasons"] = [f"Ambiguous Codex root match for session_id: {session_id}"]
                continue
            else:
                if strict_identity:
                    phase["usage_reasons"] = [f"No Codex root matches recorded session_id: {session_id}"]
                    continue
                notes.append(f"Phase {phase['phase_id']} session_id {session_id!r} matches no Codex root; searched all roots")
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
            if strict_identity and ((phase.get("session_id"), call) in ambiguous_calls
                                    or call in unknown_session_calls and global_call_counts[call] > 1):
                phase["usage_reasons"] = ["Tool call is bound to multiple phases"]
                continue
            resolved_paths = []
            search_roots = ([root for root in all_roots if root["thread_id"] in subtrees]
                            if strict_identity and session_id else all_roots)
            for root in search_roots:
                resolved_path = codex_resolve_tool_call(root["path"], tool_use_by_phase[phase["phase_id"]])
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
        contexts = sorted([(ts, m) for ts, m in t["turn_contexts"] if ts is not None], key=lambda item: item[0])
        if baseline is None:
            state = {"baseline": None, "real": [], "reasons": [base_reason] if base_reason else [],
                     "crosscheck": {"available": False, "equal": None, "reason": base_reason, "baseline": None}}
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
        phase["transcript"] = {"usage": sums, "models": models, "requests": count,
                               "complete": complete, "reasons": reasons or []}
        phase["ocx"] = {"source": "codex per-request usage (token_count last_usage; fork-baseline; window attribution)",
                        "usage": sums, "models": models, "requests": count, "complete": complete,
                        "reasons": reasons, "thread_id": thread["thread_id"], "agent_path": thread["agent_path"],
                        "baseline": state["baseline"],
                        "vs_transcript": {"requests_equal": True, "transcript_output_tokens": sums["output_tokens"],
                                          "output_tokens_equal": True, "disagreements": {}},
                        "crosscheck": state["crosscheck"]}
        phase.update(usage=sums, models=models, requests=count,
                     usage_source="codex per-request usage (token_count last_usage; fork-baseline; window attribution)",
                     usage_complete=complete, usage_reasons=reasons,
                     correlation_complete=True,
                     accounting_complete=phase.get("event_valid", True) and complete)
        individual = []
        for event in events:
            request_id = f"{thread['thread_id']}#{event[0]}"
            values, _, _, _, _ = codex_usage_sums([(request_id, event[1], event[2])], models)
            individual.append({"usage": {field: value for field, value in values.items() if value is not None}})
        if individual:
            phase["known_subtotals"] = transcript_subtotals(individual)
        if observations is not None:
            for event in events:
                model = codex_model_at(event[1], state["contexts"])
                request_id = codex_observation_id(thread["thread_id"], event)
                if request_id is None:
                    continue
                item_usage, _, _, _, _ = codex_usage_sums([(request_id, event[1], event[2])], [model] if model else [])
                observations.append({"kind": "request", "host": "codex", "scope": "phase",
                                     "phase_id": phase["phase_id"], "session_id": phase.get("session_id"),
                                     "agent_id": phase.get("agent_id"), "thread_id": thread["thread_id"],
                                     "request_id": request_id, "at": event[1].isoformat() if event[1] else None,
                                     "models": [model] if model else [], "usage": item_usage,
                                     "source": phase["usage_source"]})
        if events:
            phase["model_breakdown"] = model_breakdown(
                [(codex_model_at(event[1], state["contexts"]),
                  (f"{thread['thread_id']}#{event[0]}", event[1], event[2])) for event in events], "codex")
    phase_bound_roots = [root for root in all_roots if all_subtrees[root["thread_id"]] & matched_agent_threads]
    run_root_ids = {root["thread_id"] for root in declared_roots + phase_bound_roots}
    run_subtrees = set().union(*(all_subtrees[tid] for tid in run_root_ids)) if run_root_ids else set()
    other_roots = {t["thread_id"] for t in threads if t["thread_source"] == "user"
                   and t["cwd"] and t["cwd"] != str(workspace) and t["thread_id"] not in run_root_ids}
    other_threads = set(other_roots)
    changed = True
    while changed:
        before = len(other_threads)
        other_threads.update(t["thread_id"] for t in threads if t.get("parent_thread_id") in other_threads)
        changed = len(other_threads) != before
    buckets = {k: set() for k in ("in_phase", "in_run_outside_phases", "outside_run", "unknown_time", "ambiguous", "other_sessions")}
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
            elif tid in run_root_ids and not in_session_window(session_windows, t.get("session_id") or tid, moment, "codex"):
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
        in_window = [e for e in real if wall_start and wall_end and e[1] is not None and wall_start <= e[1] <= wall_end]
        outside_phases = [e for e in in_window
                          if not any(first <= e[1] <= last for (_p, first, last) in phases_of_thread.get(tid, []))]
        resolved = [codex_model_at(e[1], state["contexts"]) for e in real]
        models = sorted({m for m in resolved if m})
        total_sums, total_models, total_count, total_complete, total_reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in real], models)
        in_sums, _, in_count, in_complete, in_reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in in_window], models)
        out_sums, _, out_count, out_complete, out_reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in outside_phases], models)
        tb = thread_buckets.get(tid, {k: set() for k in buckets})
        label = t["agent_path"] or tid
        agents[label] = {"thread_id": tid, "agent_path": t["agent_path"], "parent_thread_id": t["parent_thread_id"],
                         "total": {**total_sums, "requests": total_count, "models": total_models,
                                   "complete": total_complete, "reasons": total_reasons},
                         "transcript_wide_total": {**total_sums, "requests": total_count, "models": total_models,
                                                   "complete": total_complete, "reasons": total_reasons},
                         "in_run": {**in_sums, "requests": in_count, "models": models,
                                    "complete": in_complete, "reasons": in_reasons},
                         "outside_recorded_phases": {**out_sums, "requests": out_count, "models": models,
                                                     "complete": out_complete, "reasons": out_reasons},
                         "buckets": {k: len(v) for k, v in tb.items()},
                         "outside_run": {"requests": len(tb.get("outside_run", set())), "complete": in_complete, "reasons": []},
                         "unknown_time": {"requests": len(tb.get("unknown_time", set())), "complete": in_complete, "reasons": []},
                         "ambiguous": {"requests": len(tb.get("ambiguous", set())), "complete": in_complete, "reasons": []}}
    phase_bound_roots = [root for root in all_roots
                         if all_subtrees[root["thread_id"]] & matched_agent_threads]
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
            rows_in_window = [e for e in state["real"]
                              if wall_start and wall_end and e[1] is not None and wall_start <= e[1] <= wall_end
                              and in_session_window(session_windows, root.get("session_id") or root["thread_id"], e[1], "codex")]
            resolved = [codex_model_at(e[1], state["contexts"]) for e in rows_in_window]
            models = sorted({m for m in resolved if m})
            sums, rmodels, rcount, rcomplete, rreasons = codex_usage_sums(
                [(f"{root['thread_id']}#{e[0]}", e[1], e[2]) for e in rows_in_window], models)
            if any(m is None for m in resolved):
                rreasons = sorted(set(rreasons) | {"Unknown model for some requests (no turn_context at or before request)"})
                rcomplete = False
            if state["reasons"]:
                rreasons = sorted(set(rreasons) | set(state["reasons"]))
                rcomplete = False
            if observations is not None:
                for event, model in zip(rows_in_window, resolved):
                    request_id = codex_observation_id(root["thread_id"], event)
                    if request_id is None:
                        continue
                    usage, _, _, _, _ = codex_usage_sums([(request_id, event[1], event[2])], [model] if model else [])
                    observations.append({"kind": "request", "host": "codex", "scope": "orchestrator",
                                         "session_id": root.get("session_id"), "thread_id": root["thread_id"],
                                         "request_id": request_id, "at": event[1].isoformat() if event[1] else None,
                                         "models": [model] if model else [], "usage": usage,
                                         "source": "codex token_count last_usage"})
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
            "roots": [{"thread_id": root["thread_id"], "session_id": root.get("session_id"),
                       **root_sums, "requests": root_count, "models": root_models,
                       "complete": root_complete, "reasons": root_reasons,
                       "context": next((sample for sample in reversed(root.get("context_samples", []))
                                        if wall_start and at(sample["at"]) >= wall_start
                                        and (not wall_end or at(sample["at"]) <= wall_end)), None)}
                      for root, root_sums, root_models, root_count, root_complete, root_reasons in per_root],
        }
        if meta.get("usage_schema_version") == 1 and missing_declared:
            orchestrator_usage["known_requests"] = orchestrator_usage["requests"]
            orchestrator_usage["requests"] = None
            orchestrator_usage["complete"] = False
            orchestrator_usage["reasons"].append("Missing declared Codex sessions: " + ", ".join(missing_declared))
    other_sessions = {}
    uncorrelated = {}
    for t in threads:
        tid = t["thread_id"]
        if tid in matched_agent_threads or tid in run_root_ids:
            continue
        state = stream[tid]
        rows_in_window = [e for e in state["real"]
                          if wall_start and wall_end and e[1] is not None and wall_start <= e[1] <= wall_end]
        if not rows_in_window:
            continue
        resolved = [codex_model_at(e[1], state["contexts"]) for e in rows_in_window]
        models = sorted({m for m in resolved if m})
        sums, smodels, count, complete, reasons = codex_usage_sums(
            [(f"{tid}#{e[0]}", e[1], e[2]) for e in rows_in_window], models)
        bucket = {**sums, "requests": count, "models": smodels, "complete": complete, "reasons": reasons}
        if run_roots and t.get("agent_path") and t.get("parent_thread_id") in run_subtrees:
            uncorrelated[t["agent_path"] or tid] = bucket
        elif tid in other_threads:
            other_sessions[tid] = bucket
    notes = list(dict.fromkeys(notes))
    return {"available": available,
            "reason": None if available else f"no Codex rollout transcripts found in {os.environ.get(CODEX_ENV) or 'default dirs'}",
            "source": (os.environ.get(CODEX_ENV) or "~/.codex/sessions, ~/.codex-personal/sessions, ~/.codex-personal/archived_sessions"),
            "join": "codex thread/agent exact join (agent_path + parent_thread_id)",
            "agents": agents, "orchestrator": orchestrator_usage,
            "coverage": coverage,
            "other_sessions_in_window": other_sessions,
            "uncorrelated_agents_in_window": uncorrelated,
            "unattributed_in_window": {"requests": 0, "complete": True, "reasons": [], "note": "Every Codex request belongs to a rollout thread"},
            "notes": notes,
            "scope": "phase usage is per-request and window-scoped, orchestrator/coverage are window-scoped"}


def seal_audit(seals):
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
                item["actual_sha256"] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            except FileNotFoundError:
                result["missing"].append(item)
            except OSError as exc:
                result["unreadable"].append({**item, "reason": type(exc).__name__})
            else:
                if item["actual_sha256"] != expected:
                    result["hash_mismatch"].append(item)
    result["intact"] = not any(result[k] for k in ("missing", "unreadable", "hash_mismatch", "malformed"))
    return result


def phase_inputs(path):
    """Only recognized unversioned CLI inputs are excluded, not an entire prefix."""
    value = read(path)
    suffix = "-start.json" if path.name.endswith("-start.json") else "-end.json"
    return (isinstance(value, dict) and path.name.startswith("in-") and
            value.get("schema_version") is None and value.get("event") in {"phase-start", "phase-end"} and
            isinstance(value.get("phase_id"), str) and path.name != value["phase_id"] + suffix and
            isinstance(value.get("run_id"), str) and isinstance(value.get("workflow"), str))


def saved_observations(run_dir, run_id):
    path = run_dir / "usage.json"
    if not path.exists() and not path.is_symlink():
        return [], None
    if path.is_symlink():
        return [], "Usage artifact is a symlink"
    saved = read(path)
    if (not isinstance(saved, dict) or saved.get("schema_version") != 1 or saved.get("run_id") != run_id
            or not isinstance(saved.get("observations"), dict)):
        return [], "Invalid or unsupported usage artifact"
    items = []
    for digest, item in saved["observations"].items():
        if not isinstance(item, dict):
            return [], "Invalid usage observation"
        encoded = json.dumps(item, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
        if hashlib.sha256(encoded).hexdigest() != digest:
            return [], "Usage observation hash mismatch"
        items.append(item)
    return items, None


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
    """Deduplicate saved requests and retain partial fields and conflicts."""
    requests = [item for item in items if item.get("kind") == "request" and item.get("scope") == "phase"
                and isinstance(item.get("request_id"), str) and item.get("host") in {"claude", "codex"}]
    owners = {}
    for item in items:
        if (item.get("kind") == "request" and item.get("scope") in {"phase", "orchestrator"}
                and isinstance(item.get("request_id"), str) and item.get("host") in {"claude", "codex"}):
            owner = item.get("phase_id") if item["scope"] == "phase" else "__orchestrator__"
            owners.setdefault((item["host"], item["request_id"]), set()).add(owner)
    groups, reasons = {}, []
    start, end = at(phase.get("start_at")), at(phase.get("end_at"))
    for item in requests:
        if item.get("phase_id") != phase["phase_id"]:
            continue
        identity = (item["host"], item["request_id"])
        if len(owners[identity]) != 1:
            reasons.append(f"Request attributed to multiple phases: {item['request_id']}")
            continue
        moment = at(item.get("at"))
        if moment is None or start is None or moment < start or (end and moment > end):
            reasons.append(f"Request outside known phase boundaries: {item['request_id']}")
            continue
        groups.setdefault(identity, []).append(item)
    normalized = []
    for identity, candidates in sorted(groups.items()):
        ocx = [item for item in candidates if item.get("source") == "ocx exact requestId join"
               and isinstance(item.get("usage"), dict)
               and all(type(item["usage"].get(field)) is int and item["usage"][field] >= 0 for field in USAGE_FIELDS)]
        selected = ocx or [item for item in candidates if item.get("source") != "ocx exact requestId join"] or candidates
        usage = {}
        for field in USAGE_FIELDS:
            values = {item.get("usage", {}).get(field) for item in selected if isinstance(item.get("usage"), dict)
                      and type(item["usage"].get(field)) is int and item["usage"][field] >= 0}
            usage[field] = next(iter(values)) if len(values) == 1 else None
            if len(values) > 1:
                reasons.append(f"Conflicting {field} for request: {identity[1]}")
        models = {model for item in selected for model in (item.get("models") if isinstance(item.get("models"), list) else [])
                  if isinstance(model, str) and model}
        if len(models) != 1:
            reasons.append(f"Unknown or conflicting model for request: {identity[1]}")
        sources = {item.get("source") for item in selected if isinstance(item.get("source"), str)}
        normalized.append({"key": identity, "usage": usage, "models": sorted(models), "sources": sources})
        if ocx and any(item.get("usage") != ocx[0].get("usage") or item.get("models") != ocx[0].get("models")
                       for item in candidates if item not in ocx):
            reasons.append(f"Sources disagree for request: {identity[1]}")
    if not normalized:
        return None, sorted(set(reasons))
    usage = {field: sum(item["usage"][field] for item in normalized)
             if all(item["usage"][field] is not None for item in normalized) else None for field in USAGE_FIELDS}
    subtotals = {field: {"tokens": sum(item["usage"][field] for item in normalized if item["usage"][field] is not None),
                         "known_requests": sum(item["usage"][field] is not None for item in normalized),
                         "observed_requests": len(normalized)} for field in USAGE_FIELDS}
    groups_by_model = {}
    for item in normalized:
        if len(item["models"]) == 1:
            groups_by_model.setdefault(item["models"][0], []).append(item)
    breakdown = []
    for model, group in sorted(groups_by_model.items()):
        breakdown.append({"model": model, "requests": len(group),
                          "usage": {field: sum(item["usage"][field] for item in group)
                                    if all(item["usage"][field] is not None for item in group) else None
                                    for field in USAGE_FIELDS}})
    return {"requests": len(normalized), "usage": usage, "known_subtotals": subtotals,
            "models": sorted(groups_by_model), "model_breakdown": breakdown,
            "request_keys": [list(item["key"]) for item in normalized],
            "usage_source": "saved: " + ", ".join(sorted({source for item in normalized for source in item["sources"]}))}, sorted(set(reasons))


def distinct_local_requests(saved, local):
    """Keep persisted values for overlaps and record local disagreements."""
    retained, disagreements, index = [], {}, {}
    fields = ("host", "request_id", "scope", "phase_id")
    for record in saved:
        if record.get("kind") == "request":
            identity = tuple(record.get(key) for key in fields)
            index.setdefault(identity, []).append(record)
    for item in local:
        matching = index.get(tuple(item.get(key) for key in fields), [])
        if not matching:
            retained.append(item)
            continue
        if not any(record.get("usage") == item.get("usage") and record.get("models") == item.get("models")
                   for record in matching):
            key = (item.get("scope"), item.get("phase_id"))
            disagreements.setdefault(key, []).append(str(item.get("request_id")))
    return retained, disagreements


def apply_saved_usage(run_dir, run_id, phases, live, window_start, window_end, local_requests=(), session_windows=None):
    """Prefer durable observations for the same recorded phase boundaries."""
    items, error = saved_observations(run_dir, run_id)
    if error:
        return [error]
    if not items:
        return []
    new_local_requests, request_disagreements = distinct_local_requests(items, local_requests)
    for phase in phases:
        if "Conflicting host identities for phase" in phase.get("usage_reasons", []):
            continue
        matches = [item for item in items if item.get("kind") == "phase_measurement"
                   and item.get("phase_id") == phase["phase_id"] and item.get("start_at") == phase.get("start_at")
                   and (item.get("end_at") == phase.get("end_at") or item.get("end_at") is None)
                   and type(item.get("requests")) is int and item["requests"] > 0]
        if not matches:
            continue
        selected = max(matches, key=lambda item: (item["requests"], bool(item.get("usage_complete")),
                                                   json.dumps(item, sort_keys=True)))
        for key in ("agent_id", "session_id", "tool_use_id"):
            if not phase.get(key) and selected.get(key):
                phase[key] = selected[key]
                phase.get("identity_reasons", {}).pop(key, None)
        if phase.get("correlation_complete") and phase.get("requests") == selected["requests"]:
            differences = {key: {"saved": selected.get(key), "local": phase.get(key)}
                           for key in ("models", "usage") if selected.get(key) != phase.get(key)}
            if differences:
                phase["usage_disagreement"] = differences
        for key in ("requests", "models", "usage", "usage_complete", "usage_reasons", "correlation_complete",
                    "model_breakdown", "known_subtotals", "source_comparison"):
            if key in selected:
                phase[key] = selected[key]
        comparisons = {json.dumps(item["source_comparison"], sort_keys=True): item["source_comparison"]
                       for item in matches if isinstance(item.get("source_comparison"), dict)
                       and item["source_comparison"].get("disagreements")}
        if comparisons:
            phase["source_comparisons"] = [comparisons[key] for key in sorted(comparisons)]
        phase["usage_source"] = "saved: " + (selected.get("usage_source") or "unknown")
        disagreement_ids = request_disagreements.get(("phase", phase["phase_id"]), [])
        if disagreement_ids:
            phase["usage_disagreement"] = {**phase.get("usage_disagreement", {}),
                                           "request_ids": sorted(set(disagreement_ids))}
        merged, merge_reasons = merged_phase_requests([*items, *new_local_requests], phase)
        if merged:
            saved_ids = {(item.get("host"), item.get("request_id")) for item in items
                         if item.get("kind") == "request" and item.get("phase_id") == phase["phase_id"]}
            additional = any(item.get("phase_id") == phase["phase_id"] and
                             (item.get("host"), item.get("request_id")) not in saved_ids for item in new_local_requests)
            if additional:
                merged["usage_source"] = merged["usage_source"].replace("saved:", "saved + local:", 1)
            phase.update(merged)
            complete_snapshot = any(item.get("end_at") == phase.get("end_at") and item.get("end_at") is not None
                                    and item.get("usage_complete") and item.get("requests") == merged["requests"]
                                    and item.get("request_keys") == merged["request_keys"]
                                    for item in matches)
            phase["usage_complete"] = bool(complete_snapshot and not merge_reasons
                                           and all(value is not None for value in merged["usage"].values()))
            phase["usage_reasons"] = sorted(set(phase.get("usage_reasons") or []) | set(merge_reasons))
            if not complete_snapshot:
                phase["usage_reasons"].append("No complete snapshot covers all retained requests")
            if any(item.get("requests", 0) > merged["requests"] for item in matches):
                phase["usage_reasons"].append("Some request identities collide or could not be retained")
        elif merge_reasons:
            phase.update(requests=None, usage={field: None for field in USAGE_FIELDS}, models=[],
                         usage_complete=False, correlation_complete=False, usage_reasons=merge_reasons)
        phase["accounting_complete"] = bool(phase.get("event_valid") and selected.get("correlation_complete")
                                             and phase.get("correlation_complete") and phase.get("usage_complete"))
    excluded_keys = {(item.get("host"), item.get("request_id")) for item in items
                     if item.get("kind") == "request" and item.get("scope") == "orchestrator"
                     and at(item.get("at")) and not in_session_window(session_windows or {}, item.get("session_id"), at(item.get("at")), item.get("host"))}
    windows = [item for item in items if item.get("kind") == "window_measurement"
               and item.get("source_available") and isinstance(item.get("window"), dict)
               and at(item["window"].get("start")) == window_start and at(item["window"].get("end")) == window_end
               and isinstance(item.get("orchestrator"), dict)
               and type(item["orchestrator"].get("requests")) is int and item["orchestrator"]["requests"] > 0
               and isinstance(item.get("request_keys"), list)
               and not any(isinstance(key, list) and len(key) == 2 and tuple(key) in excluded_keys
                           for key in item["request_keys"])]
    matching_windows = [item for item in items if item.get("kind") == "window_measurement"
                        and item.get("source_available") and isinstance(item.get("window"), dict)
                        and at(item["window"].get("start")) == window_start
                        and at(item["window"].get("end")) == window_end]
    if windows:
        selected = max(windows, key=lambda item: (item["orchestrator"]["requests"],
                                                   bool(item["orchestrator"].get("complete")),
                                                   json.dumps(item, sort_keys=True)))
        current = live.get("orchestrator")
        if isinstance(current, dict) and current.get("requests") == selected["orchestrator"]["requests"]:
            fields = ("requests", "models", "input_tokens", "fresh_input_tokens", "output_tokens",
                      "cache_read_input_tokens", "cache_creation_input_tokens")
            difference = {key: {"saved": selected["orchestrator"].get(key), "local": current.get(key)}
                          for key in fields if selected["orchestrator"].get(key) != current.get(key)}
            if difference:
                live["orchestrator_disagreement"] = difference
        live["orchestrator"] = {**selected["orchestrator"], "usage_source": "saved: " + (selected.get("source") or "unknown")}
    coverage_windows = [item for item in matching_windows if isinstance(item.get("coverage"), dict)
                        and isinstance(item.get("request_keys"), list)
                        and not any(isinstance(key, list) and len(key) == 2 and tuple(key) in excluded_keys
                                    for key in item["request_keys"])]
    if coverage_windows:
        selected_coverage = max(coverage_windows, key=lambda item: (len(item["request_keys"]), json.dumps(item, sort_keys=True)))
        live["coverage"] = selected_coverage["coverage"]
    orchestrator_items = []
    for item in [*items, *new_local_requests]:
        if item.get("kind") == "request" and item.get("scope") == "orchestrator":
            moment = at(item.get("at"))
            if moment and not in_session_window(session_windows or {}, item.get("session_id"), moment, item.get("host")):
                continue
            orchestrator_items.append({**item, "scope": "phase", "phase_id": "__orchestrator__"})
        else:
            orchestrator_items.append(item)
    saved_orchestrator = [item for item in items if item.get("kind") == "request" and item.get("scope") == "orchestrator"]
    if request_disagreements.get(("orchestrator", None)):
        live["orchestrator_disagreement"] = {**live.get("orchestrator_disagreement", {}),
            "request_ids": sorted(set(request_disagreements[("orchestrator", None)]))}
    if window_start and window_end and saved_orchestrator:
        merged, merge_reasons = merged_phase_requests(orchestrator_items, {
            "phase_id": "__orchestrator__", "start_at": window_start.isoformat(), "end_at": window_end.isoformat()})
        if merged:
            saved_ids = {(item.get("host"), item.get("request_id")) for item in saved_orchestrator}
            if any(item.get("scope") == "orchestrator" and (item.get("host"), item.get("request_id")) not in saved_ids
                   for item in new_local_requests):
                merged["usage_source"] = merged["usage_source"].replace("saved:", "saved + local:", 1)
            exact_snapshot = any(item["orchestrator"].get("requests") == merged["requests"]
                                 and item.get("request_keys") == merged["request_keys"]
                                 and item["orchestrator"].get("complete") for item in windows)
            reasons = list(merge_reasons)
            if not exact_snapshot:
                reasons.append("No complete snapshot covers all retained orchestrator requests")
            current_orchestrator = live.get("orchestrator")
            unknown_count = (not exact_snapshot and
                             ((isinstance(current_orchestrator, dict)
                               and current_orchestrator.get("requests") is None
                               and current_orchestrator.get("known_requests") is not None)
                              or any(isinstance(item.get("orchestrator"), dict)
                                     and item["orchestrator"].get("requests") is None
                                     and item["orchestrator"].get("known_requests") is not None
                                     for item in matching_windows)))
            if unknown_count:
                reasons.append("Orchestrator request count unavailable for one host")
            live["orchestrator"] = {
                "requests": None if unknown_count else merged["requests"],
                "known_requests": merged["requests"] if unknown_count else None, "models": merged["models"],
                "fresh_input_tokens": merged["usage"]["input_tokens"],
                **{field: merged["usage"][field] for field in USAGE_FIELDS if field != "input_tokens"},
                "usage_source": merged["usage_source"], "known_subtotals": merged["known_subtotals"],
                "model_breakdown": merged["model_breakdown"],
                "complete": bool(not unknown_count and exact_snapshot and not reasons and all(v is not None for v in merged["usage"].values())),
                "reasons": reasons,
                "roots": (live.get("orchestrator") or {}).get("roots", []),
                "source_comparison": (live.get("orchestrator") or {}).get("source_comparison"),
            }
    contexts = {}
    for item in items:
        if item.get("kind") != "window_measurement" or not isinstance(item.get("orchestrator"), dict):
            continue
        for root in item["orchestrator"].get("roots", []):
            if not isinstance(root, dict) or not isinstance(root.get("context"), dict):
                continue
            moment = at(root["context"].get("at"))
            if not moment or not window_start or not window_end or not window_start <= moment <= window_end:
                continue
            key = (root.get("thread_id"), root.get("session_id"))
            if key not in contexts or moment > at(contexts[key]["context"].get("at")):
                contexts[key] = {"thread_id": key[0], "session_id": key[1], "context": root["context"]}
    orchestrator = live.get("orchestrator")
    if isinstance(orchestrator, dict) and window_start and window_end:
        comparisons = {}
        for item in items:
            if item.get("kind") != "window_measurement" or not isinstance(item.get("window"), dict):
                continue
            first, last = at(item["window"].get("start")), at(item["window"].get("end"))
            source = item.get("orchestrator")
            comparison = source.get("source_comparison") if isinstance(source, dict) else None
            if (first and last and window_start <= first <= last <= window_end
                    and isinstance(comparison, dict) and comparison.get("disagreements")):
                comparisons[json.dumps(comparison, sort_keys=True)] = comparison
        if comparisons:
            orchestrator["source_comparisons"] = [comparisons[key] for key in sorted(comparisons)]
    if isinstance(orchestrator, dict) and contexts:
        roots = list(orchestrator.get("roots") or [])
        for index, root in enumerate(roots):
            if isinstance(root, dict):
                key = (root.get("thread_id"), root.get("session_id"))
                context = root.get("context")
                if key in contexts:
                    if not isinstance(context, dict) or not at(context.get("at")) or at(context.get("at")) < at(contexts[key]["context"].get("at")):
                        roots[index] = {**root, "context": contexts[key]["context"]}
                    contexts.pop(key)
        orchestrator["roots"] = [*roots, *contexts.values()]
    if any(item.get("kind") == "request" and item.get("scope") == "phase" for item in items):
        covered = set()
        for phase in phases:
            merged, _ = merged_phase_requests([*items, *new_local_requests], phase)
            if merged:
                covered.update(tuple(key) for key in merged["request_keys"])
        live["coverage"]["in_phase"] = {"requests": len(covered),
            "request_ids": [host + ":" + identifier for host, identifier in sorted(covered)],
            "source": "retained and attributable local requests"}
    return sorted({reason for item in items if item.get("kind") == "capture_limitation"
                   for reason in item.get("reasons", []) if isinstance(reason, str)})


def analyze(run_dir, project, session_override=None, workspace=None, observations=None, observation_until=None,
            usage_only=False, calculate_cost=True):
    meta = read(run_dir / "run.json") or {}
    run_id = meta.get("run_id", run_dir.name)
    contract = read(run_dir / "contract.json") or {}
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
    starts = [p for p in directory.glob("*-start.json") if not phase_inputs(p)]
    if not session_override:
        for path in starts:
            boundary = read(path)
            if not isinstance(boundary, dict) or boundary.get("run_id") != run_id or boundary.get("workflow") != contract.get("workflow"):
                continue
            session = boundary.get("session_id")
            if isinstance(session, str) and re.fullmatch(r"[A-Za-z0-9_-]+", session) and session not in sessions:
                sessions.append(session)
    event_errors = []
    completion = read(run_dir / "completion.json") or {}
    declared_start, declared_end = at(meta.get("started_at")), at(completion.get("at"))
    for path in sorted(starts, key=lambda p: p.name):
        start = read(path)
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
        end = read(end_path)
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
        valid = valid and end.get("start_sha256") == hashlib.sha256(path.read_bytes()).hexdigest()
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
        if phase_inputs(path):
            continue
        value = read(path)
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
    state_times = [at((read(path) or {}).get("at")) for path in run_dir.glob("**/state-*.json")]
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
    for repo in contract.get("repos", []):
        states = []
        for path in (run_dir / repo).glob("state-*.json"):
            match = re.fullmatch(r"state-(\d+)\.json", path.name)
            item = read(path)
            if match and isinstance(item, dict):
                states.append((int(match[1]), item))
        latest = max(states, default=(0, {}))[1]
        audit = ({"intact": False} if usage_only else seal_audit(latest.get("artifact_hashes")))
        intact = audit["intact"]
        repo_status[repo] = {"status": latest.get("status"), "recorded_status": latest.get("status"),
                            "recorded_goals_verified": latest.get("status") == "verified",
                            "recorded_review_clean": latest.get("status") in {"reviewed", "gates-passed", "verified"} and not latest.get("review_acceptance_path") and not latest.get("deferred_finding_ids"),
                            "artifacts_intact": intact, "seal_audit": audit,
                            "goals_verified": intact and latest.get("status") == "verified",
                            "review_clean": intact and latest.get("status") in {"reviewed", "gates-passed", "verified"} and not latest.get("review_acceptance_path") and not latest.get("deferred_finding_ids")}
    completion_audit = ({"intact": False} if usage_only else seal_audit(completion.get("artifact_hashes")))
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
