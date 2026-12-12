"""Accept a validated slice review through the ordinary evidence-validating transition.

The caller holds the run scheduler lock, as for other scheduler transitions.
"""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_slice_accept_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


repository_review = load("autonomous_review")
workflow = repository_review.workflow
journal = repository_review.journal
runtime = repository_review.phase.agent_operation.runtime_access


def advance(project_root, contract_path, repo, slice_id):
    project, contract = Path(project_root), Path(contract_path)
    if not project.is_absolute() or not contract.is_absolute() or contract.name != "contract.json":
        raise ValueError("Slice acceptance requires absolute project and contract paths")
    workflow.state.relative_path(slice_id)
    value = workflow.contract(str(contract))
    schedule = value.get("slice_schedules", {}).get(repo, {}).get("path")
    workflow.selected_slice(value, repo, slice_id, schedule)
    directory = contract.parent / repo / "slices" / slice_id
    events = workflow.history(directory, value)
    if not events or events[-1][2].get("status") not in {"reviewed", "reviewed-with-findings"}:
        raise ValueError("Autonomous slice acceptance requires a current validated review")
    workflow.audit_slice_history(str(contract), repo, slice_id, strict=True)
    previous_path, previous = events[-1][1:]
    state_hash = workflow.guarded_sha(previous_path, value)
    request_path = directory / ("auto-accept-" + state_hash + ".json")
    out = directory / ("state-" + str(len(events) + 1) + ".json")
    runtime.guard(contract, [project, request_path, out])
    request = {"status": "accepted", "source_manifest": previous["source_manifest"],
               "base_manifest": previous["base_manifest"], "touched": previous["touched"]}
    try:
        journal.publish(request_path, request, policy_contract=str(contract))
    except FileExistsError:
        observed, _ = journal.read(request_path)
        if observed != request:
            raise ValueError("Existing slice acceptance differs from the reviewed slice")
    repository_review.helper(project, "slice-transition", "--contract", contract, "--repo", repo,
                             "--slice", slice_id, "--schedule", schedule, "--file", request_path, "--out", out)
    return {"status": "accepted", "state_path": str(out)}
