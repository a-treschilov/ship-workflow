"""Bind and decode an operation-bound slice gate-repair handoff."""

import importlib.util
import json
from pathlib import Path


spec = importlib.util.spec_from_file_location("ship_slice_gate_result_common", Path(__file__).with_name("agent_repair_result.py"))
common = importlib.util.module_from_spec(spec)
spec.loader.exec_module(common)
decode = common.decode_gate
checkpoint = common.gate_checkpoint


def reconciliation_marker(reference, paths):
    return "SLICE_GATE_RECONCILIATION=" + json.dumps({"reference": reference, "unregistered_paths": sorted(paths)},
                                                       ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def bound_prompt(value, repo, slice_id, previous_path, previous, task_path, schedule_sha256, reservation):
    context = {"repo": repo, "repo_path": value["repo_paths"][repo], "slice_id": slice_id,
               "state_path": str(previous_path), "source_manifest": previous["source_manifest"],
               "author_agent_id": previous["author_agent_id"], "task_path": str(task_path),
               "schedule_sha256": schedule_sha256, "reservation": reservation}
    return "Bound slice gate repair inputs (JSON):\n" + json.dumps(context, ensure_ascii=True, sort_keys=True) + "\n\n"


def handoff_paths(handoff, evidence_dir):
    evidence = Path(evidence_dir)
    if not evidence.is_absolute() or not isinstance(handoff, dict):
        raise ValueError("Invalid slice gate repair artifact root")
    values = [handoff.get("capsule")]
    if handoff.get("matrix") is not None:
        values.append(handoff["matrix"])
    if any(not isinstance(item, str) or "\0" in item or not Path(item).is_absolute()
           or ".." in Path(item).parts for item in values):
        raise ValueError("Slice gate repair handoff must use safe absolute paths")
    draft = Path(values[0])
    matrix = Path(values[1]) if len(values) == 2 else None
    if not draft.is_relative_to(evidence) or draft == evidence or (matrix is not None
            and (matrix.parent != evidence / "matrix" or matrix.suffix != ".json")):
        raise ValueError("Slice gate repair handoff must stay within its assigned evidence directory")
    return draft, matrix
