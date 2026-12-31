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
runtime = load("runtime_access")
workflow, journal = evidence.workflow, evidence.journal


BoundJournal = runtime.BoundJournal


def advance(project, contract, value, *, verify_completion, preparation_path=None, inventory_path=None, selection_path=None,
            inherited_policy=(), expected_contract_sha256=None):
    """Start or resume a single source-bound archive transaction."""
    project, contract = Path(project), Path(contract)
    selected_journal = (BoundJournal(journal, contract, inherited_policy, expected_contract_sha256)
                        if inherited_policy or expected_contract_sha256 is not None else journal)
    def verify_binding():
        runtime.guard(contract, [], inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    verify_binding()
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
            verify_binding()
            evidence.verify_artifacts(contract, value, preparation_path, inventory_path, selection_path)
        def eligible(path):
            verify_binding()
            return guard.eligible(path, contract, value, workflow=workflow)
        prepared = transaction.prepare(project, contract, value, preparation_path, inventory_path, selection_path,
            workflow=workflow, journal=selected_journal, verify_selection=verify_selection, eligible_path=eligible)
        transaction_path = Path(prepared["transaction_path"])
        intent, _ = transaction.read_record(transaction_path, value, workflow=workflow)
    def proofs(current):
        verify_binding()
        return evidence.verify_artifacts(contract, value, current["preparation_path"], current["inventory_path"],
                                         current["selection_path"])
    def eligible(path):
        verify_binding()
        return guard.eligible(path, contract, value, workflow=workflow)
    source = Path(intent["source_path"])
    workflow.guard_path(source, value)
    ready = contract.parent / "archive/publication-ready.json"
    workflow.guard_path(ready, value)
    if workflow.guarded_exists(source, value) and not workflow.guarded_exists(ready, value):
        verify_binding()
        transaction.apply_prepared(project, contract, value, transaction_path, workflow=workflow, journal=selected_journal,
                                   verify_proofs=proofs, eligible_path=eligible)
    verify_binding()
    transaction.finalize(project, contract, value, workflow=workflow, journal=selected_journal,
                         verify_proofs=proofs, eligible_path=eligible)
    current = workflow.contract(str(contract), inherited_policy=inherited_policy, expected_sha256=expected_contract_sha256)
    result = verify_completion(contract, current)
    workflow.require(result.get("status") == "completed" and result.get("archive_status") == "archived",
                     "Archived completion did not pass revalidation")
    return result
