"""Reconcile a verified archive transaction without rewriting run history."""

import importlib.util
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location("ship_auto_archive_publish_" + name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


transaction = load("archive_transaction")
evidence = load("archive_evidence")
guard = load("archive_certificate_guard")
workflow, journal = evidence.workflow, evidence.journal


def advance(project, contract, value, *, verify_completion, preparation_path=None, inventory_path=None, selection_path=None):
    """Start or resume a single source-bound archive transaction."""
    project, contract = Path(project), Path(contract)
    active_path = contract.parent / "archive/active-transaction.json"
    workflow.guard_path(active_path, value)
    if workflow.guarded_exists(active_path, value):
        active, _ = journal.read(active_path)
        workflow.require(isinstance(active, dict) and isinstance(active.get("transaction_path"), str),
                         "Invalid active archive transaction")
        transaction_path = Path(active["transaction_path"])
        workflow.require(transaction_path.parent == contract.parent / "archive", "Archive transaction must be run-local")
        intent, digest = transaction.read_record(transaction_path, value, workflow=workflow)
        workflow.require(active.get("transaction_sha256") == digest, "Active archive transaction changed")
        preparation_path, inventory_path, selection_path = (intent[key] for key in
                                                             ("preparation_path", "inventory_path", "selection_path"))
    else:
        workflow.require(all(isinstance(path, (str, Path)) for path in (preparation_path, inventory_path, selection_path)),
                         "Archive publication requires reviewed preparation and index selection")
        def verify_selection():
            evidence.verify_artifacts(contract, value, preparation_path, inventory_path, selection_path)
        def eligible(path):
            return guard.eligible(path, contract, value, workflow=workflow)
        prepared = transaction.prepare(project, contract, value, preparation_path, inventory_path, selection_path,
            workflow=workflow, journal=journal, verify_selection=verify_selection, eligible_path=eligible)
        transaction_path = Path(prepared["transaction_path"])
        intent, _ = transaction.read_record(transaction_path, value, workflow=workflow)
    def proofs(current):
        return evidence.verify_artifacts(contract, value, current["preparation_path"], current["inventory_path"],
                                         current["selection_path"])
    def eligible(path):
        return guard.eligible(path, contract, value, workflow=workflow)
    source = Path(intent["source_path"])
    workflow.guard_path(source, value)
    ready = contract.parent / "archive/publication-ready.json"
    workflow.guard_path(ready, value)
    if workflow.guarded_exists(source, value) and not workflow.guarded_exists(ready, value):
        transaction.apply_prepared(project, contract, value, transaction_path, workflow=workflow, journal=journal,
                                   verify_proofs=proofs, eligible_path=eligible)
    transaction.finalize(project, contract, value, workflow=workflow, journal=journal,
                         verify_proofs=proofs, eligible_path=eligible)
    current = workflow.contract(str(contract))
    result = verify_completion(contract, current)
    workflow.require(result.get("status") == "completed" and result.get("archive_status") == "archived",
                     "Archived completion did not pass revalidation")
    return result
