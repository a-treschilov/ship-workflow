"""Capture normalized usage at a lifecycle boundary under the run lock."""

import importlib.util
from datetime import datetime, timezone
import os
from pathlib import Path
import secrets


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capture_locked(run_dir, policies=()):
    run_dir = Path(run_dir).resolve()
    workspace = run_dir.parents[2]
    package = Path(__file__).resolve().parents[3]
    analyzer_path = package / "skills/ship-analyze/telemetry.py"
    telemetry = load_module("ship_usage_analyzer", analyzer_path)
    store = load_module("ship_usage_store", Path(__file__).with_name("ship_usage_store.py"))
    project = Path(os.environ.get("SHIP_ANALYZE_TRANSCRIPTS",
                                 Path.home() / ".claude/projects" / str(workspace).replace("/", "-"))).expanduser()
    unavailable = []
    if policies:
        state = load_module("ship_usage_state", Path(__file__).with_name("ship_state.py"))
        state.guard_excluded_paths(run_dir, policies, scope=True, pinned=True)
        absent = run_dir / (".usage-unavailable-" + secrets.token_hex(16))

        def allowed(path, label):
            try:
                state.guard_excluded_paths(path.absolute(), policies, scope=True, pinned=True)
                return True
            except (OSError, ValueError):
                unavailable.append(label + " intersects read_excludes or cannot be inspected")
                return False

        if not allowed(project, "Claude transcript directory"):
            project = absent
        if not allowed(telemetry.OCX_LOG, "OCX usage log"):
            telemetry.OCX_LOG = absent
        dated, flat = telemetry.codex_roots()
        dated = [path for path in dated if allowed(path, "Codex session directory")]
        flat = [path for path in flat if allowed(path, "Codex archived directory")]
        telemetry.codex_roots = lambda: (dated, flat)
    meta = telemetry.read_run(run_dir / "run.json", run_dir) or {}
    if meta.get("usage_schema_version") != 1:
        return False
    observations = []
    report = telemetry.analyze(run_dir, project, workspace=workspace, observations=observations,
                               observation_until=datetime.now(timezone.utc), usage_only=True)
    if report is None:
        return False
    for item in observations:
        if item.get("kind") != "request":
            continue
        reasons = [f"Missing {field}" for field in telemetry.USAGE_FIELDS
                   if item.get("usage", {}).get(field) is None]
        if len(item.get("models", [])) != 1:
            reasons.append("Request model unavailable or ambiguous")
        item["usage_complete"] = not reasons
        item["usage_reasons"] = reasons
    fields = ("phase_id", "session_id", "agent_id", "tool_use_id", "identity_reasons", "start_at", "end_at", "observation_end_at", "requests", "models", "usage",
              "usage_source", "usage_complete", "usage_reasons", "correlation_complete", "accounting_complete",
              "model_breakdown", "known_subtotals")
    for phase in report["phases"]:
        if phase.get("phase") in telemetry.AGENT_PHASES:
            request_keys = sorted({(item["host"], item["request_id"]) for item in observations
                                   if item.get("kind") == "request" and item.get("scope") == "phase"
                                   and item.get("phase_id") == phase["phase_id"]})
            comparison = (phase.get("ocx") or {}).get("vs_transcript")
            observations.append({"kind": "phase_measurement", **{key: phase[key] for key in fields if key in phase},
                                 "source_comparison": comparison if isinstance(comparison, dict) else None,
                                 "request_keys": [list(key) for key in request_keys]})
    orchestrator = report["ocx"].get("orchestrator")
    request_keys = sorted({(item["host"], item["request_id"]) for item in observations
                           if item.get("kind") == "request" and item.get("scope") == "orchestrator"})
    observations.append({"kind": "window_measurement", "window": report["window"],
                         "coverage": report["coverage"], "orchestrator": orchestrator,
                         "request_keys": [list(key) for key in request_keys],
                         "source": (orchestrator or {}).get("usage_source") or report["ocx"].get("join"),
                         "source_available": bool(report["ocx"].get("available") or
                                                  isinstance(orchestrator, dict) and orchestrator.get("requests"))})
    if unavailable:
        observations.append({"kind": "capture_limitation", "reasons": sorted(set(unavailable))})
    return store.merge_locked(run_dir, meta["run_id"], observations)
