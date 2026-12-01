"""Read and validate predecessor phase envelopes during setup replacement."""

import hashlib
import json


def collect_predecessor_telemetry(
    source,
    old,
    repo,
    checked_inputs,
    checked_dirs,
    diagnostics,
    *,
    read_bytes,
    read_sha,
    list_names,
    require,
    version,
    slicer_prefix,
):
    """Read and validate a predecessor's phase envelopes under its read policy."""
    telemetry = source.parent / "telemetry"
    phases = {}
    phase_seals = {}

    def collect_phase_event(name):
        if not name.endswith(".json"):
            return
        path = telemetry / name
        data = read_bytes(path, old)
        digest = hashlib.sha256(data).hexdigest()
        event = json.loads(data)
        require(read_sha(path, old) == digest, f"Predecessor telemetry changed while reading: {path}")
        if checked_inputs is not None:
            checked_inputs[str(path)] = digest
        require(isinstance(event, dict), "Malformed predecessor telemetry")
        require(
            event.get("schema_version") == version
            and event.get("run_id") == old.get("run_id")
            and event.get("workflow") == old.get("workflow")
            and event.get("repo") in {None, *old["repos"]},
            "Predecessor telemetry identity mismatch",
        )
        if event.get("phase") == "slicer":
            require(
                name.startswith(slicer_prefix) and event.get("phase_id") in old.get("slicer_telemetry", {}),
                "Unbound predecessor slicer telemetry",
            )
            return
        require(
            event.get("phase")
            in {
                "setup",
                "preflight",
                "implement",
                "pre-review",
                "review",
                "review-fix",
                "gate-fix",
                "checker",
                "requirement-check",
                "gates",
                "checkpoint-wait",
            },
            "Unknown predecessor telemetry phase",
        )
        if event.get("repo") in {None, repo} and event.get("action") in {
            "review-fix",
            "plan-gap",
            "gate-fix",
        }:
            expected_phase = "gate-fix" if event["action"] == "gate-fix" else "review-fix"
            require(event.get("phase") == expected_phase, "Conflicting predecessor phase action")
        if event.get("repo") not in {None, repo} or event.get("phase") not in {
            "implement",
            "review",
            "review-fix",
            "gate-fix",
        }:
            return
        identifier = event.get("phase_id")
        require(isinstance(identifier, str), "Invalid predecessor phase")
        phase_seals[str(path)] = digest
        pair = phases.setdefault(identifier, {})
        kind = event.get("event")
        require(kind in {"phase-start", "phase-end"} and kind not in pair, "Invalid predecessor phase event")
        suffix = "start" if kind == "phase-start" else "end"
        require(name == f"{identifier}-{suffix}.json", "Invalid predecessor phase filename")
        pair[kind] = (telemetry / name, event)

    names = list_names(telemetry, old)
    if checked_dirs is not None:
        checked_dirs[str(telemetry)] = tuple(name for name in names if name.endswith(".json"))
    for name in names:
        if diagnostics is None:
            collect_phase_event(name)
            continue
        try:
            collect_phase_event(name)
        except (ValueError, OSError, KeyError, TypeError) as error:
            diagnostics.append(
                {
                    "phase_id": name.removesuffix("-start.json").removesuffix("-end.json"),
                    "message": str(error),
                }
            )
    return phases, phase_seals
