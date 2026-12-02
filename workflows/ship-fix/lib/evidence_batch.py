"""Prepare and publish batches of evidence with per-record results."""

from pathlib import Path


def record_evidence_batch(contract_path, records, *, stop_on_fail, state, require, contract,
                          guarded_resolve, guarded_exists, resolve_batch_record, prepare_evidence_record):
    require(isinstance(records, list) and records, "Batch evidence needs a non-empty records array")
    results = []
    prepared = []
    outputs = set()
    for index, entry in enumerate(records):
        identifier = entry.get("id") if isinstance(entry, dict) else None
        try:
            require(isinstance(entry, dict), "Batch evidence record must be an object")
            repo = entry.get("repo")
            require(isinstance(repo, str) and repo, "Batch evidence record needs repo")
            out = entry.get("out")
            require(isinstance(out, str) and Path(out).is_absolute(),
                    "Batch evidence record needs an absolute out path")
            value = contract(contract_path)
            output = guarded_resolve(out, value)
            require(output.is_relative_to(guarded_resolve(contract_path, value).parent),
                    "Evidence must remain in run directory")
            require(output not in outputs and not guarded_exists(output, value),
                    f"Evidence output already exists or is duplicated: {out}")
            record = resolve_batch_record(entry, value)
            require(isinstance(record, dict), "Evidence input must be an object")
            identifier = record.get("criterion_id") or (
                record["claims"][0]["id"] if isinstance(record.get("claims"), list) and record["claims"] else None)
            record = prepare_evidence_record(contract_path, repo, record)
            identifier = record["criterion_id"]
            outputs.add(output)
            prepared.append((len(results), output, record))
            results.append({"id": identifier, "status": "ok", "path": out, "error": None})
        except (ValueError, OSError, KeyError, TypeError) as error:
            results.append({"id": identifier or (entry.get("repo") if isinstance(entry, dict) else None)
                            or f"record-{index}", "status": "failed",
                            "path": entry.get("out") if isinstance(entry, dict) else None, "error": str(error)})
            if stop_on_fail:
                break
    for index, output, record in prepared:
        try:
            state.write_once(output, record, pinned=True)
        except OSError as error:
            results[index].update(status="failed", error=str(error))
            if stop_on_fail:
                results = results[:index + 1]
                break
    return results, all(result["status"] == "ok" for result in results)
