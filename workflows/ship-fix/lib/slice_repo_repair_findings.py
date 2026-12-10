"""Validate the author dispositions and evidence for assigned repo findings."""


def validate(value, repo, slice_id, auth, applied_path, source, *, workflow, historical_seals=None, final_refresh=False):
    result = workflow.guarded_load(applied_path, value)
    review = workflow.guarded_load(auth["review_path"], value)
    workflow.bound(value, repo, result)
    workflow.state.applied(result, review)
    assigned = {identifier for identifier, owners in auth["finding_slices"].items() if slice_id in owners}
    if final_refresh:
        writers = [identifier for identifier in auth["execution_order"] if identifier in auth["edit_paths"]]
        workflow.require(len(writers) > 1 and writers[-1] == slice_id, "Repo final refresh has the wrong author")
        assigned = set(auth["finding_slices"])
    applied = {item["id"] for item in result["applied"]}
    workflow.require(assigned and applied == assigned and not result["failed"],
                     "Slice repo repair must prove every assigned finding")
    kinds = {item["id"]: item["verification_kind"] for item in review["findings"]}
    sealed = [str(applied_path)]
    for item in result["applied"]:
        workflow.require(item.get("verification_kind") == kinds[item["id"]] and item.get("evidence_paths"),
                         "Slice repo finding lacks matching evidence")
        for path in item["evidence_paths"]:
            workflow.guard_path(path, value)
            sealed += workflow.finding_proof(value, repo, path, source, item["id"], kinds[item["id"]], historical_seals)
    return sealed
