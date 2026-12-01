"""Merge run-local usage observations with available host measurements."""

import hashlib
import importlib.util
import json
from pathlib import Path

_usage_types_spec = importlib.util.spec_from_file_location(
    "ship_usage_types", Path(__file__).with_name("usage_types.py")
)
_usage_types = importlib.util.module_from_spec(_usage_types_spec)
_usage_types_spec.loader.exec_module(_usage_types)
USAGE_FIELDS = _usage_types.USAGE_FIELDS


def saved_observations(run_dir, run_id, *, read):
    path = run_dir / "usage.json"
    if not path.exists() and not path.is_symlink():
        return [], None
    if path.is_symlink():
        return [], "Usage artifact is a symlink"
    saved = read(path)
    if (
        not isinstance(saved, dict)
        or saved.get("schema_version") != 1
        or saved.get("run_id") != run_id
        or not isinstance(saved.get("observations"), dict)
    ):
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


def merged_phase_requests(items, phase, *, at):
    """Deduplicate saved requests and retain partial fields and conflicts."""
    requests = [
        item
        for item in items
        if item.get("kind") == "request"
        and item.get("scope") == "phase"
        and isinstance(item.get("request_id"), str)
        and item.get("host") in {"claude", "codex"}
    ]
    owners = {}
    for item in items:
        if (
            item.get("kind") == "request"
            and item.get("scope") in {"phase", "orchestrator"}
            and isinstance(item.get("request_id"), str)
            and item.get("host") in {"claude", "codex"}
        ):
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
        ocx = [
            item
            for item in candidates
            if item.get("source") == "ocx exact requestId join"
            and isinstance(item.get("usage"), dict)
            and all(
                type(item["usage"].get(field)) is int and item["usage"][field] >= 0 for field in USAGE_FIELDS
            )
        ]
        selected = (
            ocx
            or [item for item in candidates if item.get("source") != "ocx exact requestId join"]
            or candidates
        )
        usage = {}
        for field in USAGE_FIELDS:
            values = {
                item.get("usage", {}).get(field)
                for item in selected
                if isinstance(item.get("usage"), dict)
                and type(item["usage"].get(field)) is int
                and item["usage"][field] >= 0
            }
            usage[field] = next(iter(values)) if len(values) == 1 else None
            if len(values) > 1:
                reasons.append(f"Conflicting {field} for request: {identity[1]}")
        models = {
            model
            for item in selected
            for model in (item.get("models") if isinstance(item.get("models"), list) else [])
            if isinstance(model, str) and model
        }
        if len(models) != 1:
            reasons.append(f"Unknown or conflicting model for request: {identity[1]}")
        sources = {item.get("source") for item in selected if isinstance(item.get("source"), str)}
        normalized.append({"key": identity, "usage": usage, "models": sorted(models), "sources": sources})
        if ocx and any(
            item.get("usage") != ocx[0].get("usage") or item.get("models") != ocx[0].get("models")
            for item in candidates
            if item not in ocx
        ):
            reasons.append(f"Sources disagree for request: {identity[1]}")
    if not normalized:
        return None, sorted(set(reasons))
    usage = {
        field: sum(item["usage"][field] for item in normalized)
        if all(item["usage"][field] is not None for item in normalized)
        else None
        for field in USAGE_FIELDS
    }
    subtotals = {
        field: {
            "tokens": sum(item["usage"][field] for item in normalized if item["usage"][field] is not None),
            "known_requests": sum(item["usage"][field] is not None for item in normalized),
            "observed_requests": len(normalized),
        }
        for field in USAGE_FIELDS
    }
    groups_by_model = {}
    for item in normalized:
        if len(item["models"]) == 1:
            groups_by_model.setdefault(item["models"][0], []).append(item)
    breakdown = []
    for model, group in sorted(groups_by_model.items()):
        breakdown.append(
            {
                "model": model,
                "requests": len(group),
                "usage": {
                    field: sum(item["usage"][field] for item in group)
                    if all(item["usage"][field] is not None for item in group)
                    else None
                    for field in USAGE_FIELDS
                },
            }
        )
    return {
        "requests": len(normalized),
        "usage": usage,
        "known_subtotals": subtotals,
        "models": sorted(groups_by_model),
        "model_breakdown": breakdown,
        "request_keys": [list(item["key"]) for item in normalized],
        "usage_source": "saved: "
        + ", ".join(sorted({source for item in normalized for source in item["sources"]})),
    }, sorted(set(reasons))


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
        if not any(
            record.get("usage") == item.get("usage") and record.get("models") == item.get("models")
            for record in matching
        ):
            key = (item.get("scope"), item.get("phase_id"))
            disagreements.setdefault(key, []).append(str(item.get("request_id")))
    return retained, disagreements


def apply_saved_usage(
    run_dir,
    run_id,
    phases,
    live,
    window_start,
    window_end,
    local_requests=(),
    session_windows=None,
    *,
    read,
    at,
    in_session_window,
):
    """Prefer durable observations for the same recorded phase boundaries."""
    items, error = saved_observations(run_dir, run_id, read=read)
    if error:
        return [error]
    if not items:
        return []
    new_local_requests, request_disagreements = distinct_local_requests(items, local_requests)
    for phase in phases:
        if "Conflicting host identities for phase" in phase.get("usage_reasons", []):
            continue
        matches = [
            item
            for item in items
            if item.get("kind") == "phase_measurement"
            and item.get("phase_id") == phase["phase_id"]
            and item.get("start_at") == phase.get("start_at")
            and (item.get("end_at") == phase.get("end_at") or item.get("end_at") is None)
            and type(item.get("requests")) is int
            and item["requests"] > 0
        ]
        if not matches:
            continue
        selected = max(
            matches,
            key=lambda item: (
                item["requests"],
                bool(item.get("usage_complete")),
                json.dumps(item, sort_keys=True),
            ),
        )
        for key in ("agent_id", "session_id", "tool_use_id"):
            if not phase.get(key) and selected.get(key):
                phase[key] = selected[key]
                phase.get("identity_reasons", {}).pop(key, None)
        if phase.get("correlation_complete") and phase.get("requests") == selected["requests"]:
            differences = {
                key: {"saved": selected.get(key), "local": phase.get(key)}
                for key in ("models", "usage")
                if selected.get(key) != phase.get(key)
            }
            if differences:
                phase["usage_disagreement"] = differences
        for key in (
            "requests",
            "models",
            "usage",
            "usage_complete",
            "usage_reasons",
            "correlation_complete",
            "model_breakdown",
            "known_subtotals",
            "source_comparison",
        ):
            if key in selected:
                phase[key] = selected[key]
        comparisons = {
            json.dumps(item["source_comparison"], sort_keys=True): item["source_comparison"]
            for item in matches
            if isinstance(item.get("source_comparison"), dict)
            and item["source_comparison"].get("disagreements")
        }
        if comparisons:
            phase["source_comparisons"] = [comparisons[key] for key in sorted(comparisons)]
        phase["usage_source"] = "saved: " + (selected.get("usage_source") or "unknown")
        disagreement_ids = request_disagreements.get(("phase", phase["phase_id"]), [])
        if disagreement_ids:
            phase["usage_disagreement"] = {
                **phase.get("usage_disagreement", {}),
                "request_ids": sorted(set(disagreement_ids)),
            }
        merged, merge_reasons = merged_phase_requests([*items, *new_local_requests], phase, at=at)
        if merged:
            saved_ids = {
                (item.get("host"), item.get("request_id"))
                for item in items
                if item.get("kind") == "request" and item.get("phase_id") == phase["phase_id"]
            }
            additional = any(
                item.get("phase_id") == phase["phase_id"]
                and (item.get("host"), item.get("request_id")) not in saved_ids
                for item in new_local_requests
            )
            if additional:
                merged["usage_source"] = merged["usage_source"].replace("saved:", "saved + local:", 1)
            phase.update(merged)
            complete_snapshot = any(
                item.get("end_at") == phase.get("end_at")
                and item.get("end_at") is not None
                and item.get("usage_complete")
                and item.get("requests") == merged["requests"]
                and item.get("request_keys") == merged["request_keys"]
                for item in matches
            )
            phase["usage_complete"] = bool(
                complete_snapshot
                and not merge_reasons
                and all(value is not None for value in merged["usage"].values())
            )
            phase["usage_reasons"] = sorted(set(phase.get("usage_reasons") or []) | set(merge_reasons))
            if not complete_snapshot:
                phase["usage_reasons"].append("No complete snapshot covers all retained requests")
            if any(item.get("requests", 0) > merged["requests"] for item in matches):
                phase["usage_reasons"].append("Some request identities collide or could not be retained")
        elif merge_reasons:
            phase.update(
                requests=None,
                usage={field: None for field in USAGE_FIELDS},
                models=[],
                usage_complete=False,
                correlation_complete=False,
                usage_reasons=merge_reasons,
            )
        phase["accounting_complete"] = bool(
            phase.get("event_valid")
            and selected.get("correlation_complete")
            and phase.get("correlation_complete")
            and phase.get("usage_complete")
        )
    excluded_keys = {
        (item.get("host"), item.get("request_id"))
        for item in items
        if item.get("kind") == "request"
        and item.get("scope") == "orchestrator"
        and at(item.get("at"))
        and not in_session_window(
            session_windows or {}, item.get("session_id"), at(item.get("at")), item.get("host")
        )
    }
    windows = [
        item
        for item in items
        if item.get("kind") == "window_measurement"
        and item.get("source_available")
        and isinstance(item.get("window"), dict)
        and at(item["window"].get("start")) == window_start
        and at(item["window"].get("end")) == window_end
        and isinstance(item.get("orchestrator"), dict)
        and type(item["orchestrator"].get("requests")) is int
        and item["orchestrator"]["requests"] > 0
        and isinstance(item.get("request_keys"), list)
        and not any(
            isinstance(key, list) and len(key) == 2 and tuple(key) in excluded_keys
            for key in item["request_keys"]
        )
    ]
    matching_windows = [
        item
        for item in items
        if item.get("kind") == "window_measurement"
        and item.get("source_available")
        and isinstance(item.get("window"), dict)
        and at(item["window"].get("start")) == window_start
        and at(item["window"].get("end")) == window_end
    ]
    if windows:
        selected = max(
            windows,
            key=lambda item: (
                item["orchestrator"]["requests"],
                bool(item["orchestrator"].get("complete")),
                json.dumps(item, sort_keys=True),
            ),
        )
        current = live.get("orchestrator")
        if isinstance(current, dict) and current.get("requests") == selected["orchestrator"]["requests"]:
            fields = (
                "requests",
                "models",
                "input_tokens",
                "fresh_input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
            difference = {
                key: {"saved": selected["orchestrator"].get(key), "local": current.get(key)}
                for key in fields
                if selected["orchestrator"].get(key) != current.get(key)
            }
            if difference:
                live["orchestrator_disagreement"] = difference
        live["orchestrator"] = {
            **selected["orchestrator"],
            "usage_source": "saved: " + (selected.get("source") or "unknown"),
        }
    coverage_windows = [
        item
        for item in matching_windows
        if isinstance(item.get("coverage"), dict)
        and isinstance(item.get("request_keys"), list)
        and not any(
            isinstance(key, list) and len(key) == 2 and tuple(key) in excluded_keys
            for key in item["request_keys"]
        )
    ]
    if coverage_windows:
        selected_coverage = max(
            coverage_windows, key=lambda item: (len(item["request_keys"]), json.dumps(item, sort_keys=True))
        )
        live["coverage"] = selected_coverage["coverage"]
    orchestrator_items = []
    for item in [*items, *new_local_requests]:
        if item.get("kind") == "request" and item.get("scope") == "orchestrator":
            moment = at(item.get("at"))
            if moment and not in_session_window(
                session_windows or {}, item.get("session_id"), moment, item.get("host")
            ):
                continue
            orchestrator_items.append({**item, "scope": "phase", "phase_id": "__orchestrator__"})
        else:
            orchestrator_items.append(item)
    saved_orchestrator = [
        item for item in items if item.get("kind") == "request" and item.get("scope") == "orchestrator"
    ]
    if request_disagreements.get(("orchestrator", None)):
        live["orchestrator_disagreement"] = {
            **live.get("orchestrator_disagreement", {}),
            "request_ids": sorted(set(request_disagreements[("orchestrator", None)])),
        }
    if window_start and window_end and saved_orchestrator:
        merged, merge_reasons = merged_phase_requests(
            orchestrator_items,
            {
                "phase_id": "__orchestrator__",
                "start_at": window_start.isoformat(),
                "end_at": window_end.isoformat(),
            },
            at=at,
        )
        if merged:
            saved_ids = {(item.get("host"), item.get("request_id")) for item in saved_orchestrator}
            if any(
                item.get("scope") == "orchestrator"
                and (item.get("host"), item.get("request_id")) not in saved_ids
                for item in new_local_requests
            ):
                merged["usage_source"] = merged["usage_source"].replace("saved:", "saved + local:", 1)
            exact_snapshot = any(
                item["orchestrator"].get("requests") == merged["requests"]
                and item.get("request_keys") == merged["request_keys"]
                and item["orchestrator"].get("complete")
                for item in windows
            )
            reasons = list(merge_reasons)
            if not exact_snapshot:
                reasons.append("No complete snapshot covers all retained orchestrator requests")
            current_orchestrator = live.get("orchestrator")
            unknown_count = not exact_snapshot and (
                (
                    isinstance(current_orchestrator, dict)
                    and current_orchestrator.get("requests") is None
                    and current_orchestrator.get("known_requests") is not None
                )
                or any(
                    isinstance(item.get("orchestrator"), dict)
                    and item["orchestrator"].get("requests") is None
                    and item["orchestrator"].get("known_requests") is not None
                    for item in matching_windows
                )
            )
            if unknown_count:
                reasons.append("Orchestrator request count unavailable for one host")
            live["orchestrator"] = {
                "requests": None if unknown_count else merged["requests"],
                "known_requests": merged["requests"] if unknown_count else None,
                "models": merged["models"],
                "fresh_input_tokens": merged["usage"]["input_tokens"],
                **{field: merged["usage"][field] for field in USAGE_FIELDS if field != "input_tokens"},
                "usage_source": merged["usage_source"],
                "known_subtotals": merged["known_subtotals"],
                "model_breakdown": merged["model_breakdown"],
                "complete": bool(
                    not unknown_count
                    and exact_snapshot
                    and not reasons
                    and all(v is not None for v in merged["usage"].values())
                ),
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
            if (
                first
                and last
                and window_start <= first <= last <= window_end
                and isinstance(comparison, dict)
                and comparison.get("disagreements")
            ):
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
                    if (
                        not isinstance(context, dict)
                        or not at(context.get("at"))
                        or at(context.get("at")) < at(contexts[key]["context"].get("at"))
                    ):
                        roots[index] = {**root, "context": contexts[key]["context"]}
                    contexts.pop(key)
        orchestrator["roots"] = [*roots, *contexts.values()]
    if any(item.get("kind") == "request" and item.get("scope") == "phase" for item in items):
        covered = set()
        for phase in phases:
            merged, _ = merged_phase_requests([*items, *new_local_requests], phase, at=at)
            if merged:
                covered.update(tuple(key) for key in merged["request_keys"])
        live["coverage"]["in_phase"] = {
            "requests": len(covered),
            "request_ids": [host + ":" + identifier for host, identifier in sorted(covered)],
            "source": "retained and attributable local requests",
        }
    return sorted(
        {
            reason
            for item in items
            if item.get("kind") == "capture_limitation"
            for reason in item.get("reasons", [])
            if isinstance(reason, str)
        }
    )
