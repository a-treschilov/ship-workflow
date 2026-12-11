"""Verify a moved plan against immutable, independently reviewed run evidence."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_archive_history_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


transaction = load("archive_transaction")
evidence = load("archive_evidence")
workflow, journal = evidence.workflow, evidence.journal


def require_absent(path):
    try:
        with workflow.state.open_directory(path.parent) as directory:
            workflow.require(transaction.stat_at(directory, path.name) is None,
                             "Original plan exists during archive verification")
    except FileNotFoundError:
        pass


def verify(contract, value):
    """Accept only an absent live plan with a proven, recoverable archive transaction."""
    contract = Path(contract)
    workflow.require(contract.is_absolute() and contract.name == "contract.json"
                     and contract.parent.parent.name == ".ship-runs" and contract.parent.parent.parent.name == "plans",
                     "Invalid archived ship run location")
    project = contract.parent.parent.parent.parent
    source = Path(value["plan_path"])
    workflow.guard_path(source, value)
    require_absent(source)
    def proofs(intent):
        return evidence.verify_artifacts(contract, value, intent["preparation_path"], intent["inventory_path"],
                                         intent["selection_path"])
    intent, intent_hash, ready, ready_hash = transaction.verify_ready(
        project, contract, value, workflow=workflow, journal=journal, verify_proofs=proofs)
    require_absent(source)
    return {"status": "archived" if workflow.guarded_exists(contract.parent / "archive/publication.json", value)
            else "recovery-required", "archive_path": intent["destination_path"],
            "publication_path": str(contract.parent / "archive/publication.json"),
            "transaction_sha256": intent_hash, "ready_sha256": ready_hash}
