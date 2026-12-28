"""Bind a newly dispatched worker to its retained operation-lock inode.

The caller holds the exclusive operation lock throughout creation and supplies
the policy guard and a check that no earlier operation artifacts exist. An
identity without a published worker request is incomplete, not a launch permit.
"""

import hashlib
import json
import os
import re
import stat


def names(identifier):
    if not isinstance(identifier, str) or re.fullmatch(r"[A-Za-z0-9_-]+", identifier) is None:
        raise ValueError("Invalid worker operation identifier")
    return identifier + ".lock", identifier + "-worker-lock", identifier + "-worker-lock.json"


def _lock_identity(parent, identifier, descriptor, *, guard):
    lock, anchor, _ = names(identifier)
    guard(lock)
    guard(anchor)
    held = os.fstat(descriptor)
    named = os.stat(lock, dir_fd=parent, follow_symlinks=False)
    retained = os.stat(anchor, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid() or stat.S_IMODE(held.st_mode) & 0o077
            or held.st_nlink < 2 or not os.path.samestat(held, named) or not os.path.samestat(held, retained)):
        raise ValueError("Worker operation lock identity changed")
    guard(lock)
    guard(anchor)
    final_held = os.fstat(descriptor)
    final_named = os.stat(lock, dir_fd=parent, follow_symlinks=False)
    final_retained = os.stat(anchor, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISREG(final_held.st_mode) or final_held.st_uid != os.getuid()
            or stat.S_IMODE(final_held.st_mode) & 0o077
            or final_held.st_nlink != held.st_nlink or final_held.st_nlink < 2
            or not os.path.samestat(held, final_held) or not os.path.samestat(held, final_named)
            or not os.path.samestat(held, final_retained)):
        raise ValueError("Worker operation lock identity changed")
    return held


def verify(parent, identifier, descriptor, expected_sha256, contract_sha256, *, journal, guard):
    """Verify the original held lock and the exact immutable binding bytes."""
    lock, anchor, record_name = names(identifier)
    if (not isinstance(expected_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
            or not isinstance(contract_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", contract_sha256) is None):
        raise ValueError("Invalid worker lock binding hash")
    info = _lock_identity(parent, identifier, descriptor, guard=guard)
    guard(record_name)
    with journal.open_at(parent, record_name) as handle:
        before = os.fstat(handle.fileno())
        content = handle.read()
        record = json.loads(content)
        digest = hashlib.sha256(content).hexdigest()
        expected = {"schema_version": 1, "id": identifier, "lock": lock, "anchor": anchor,
                    "contract_sha256": contract_sha256, "device": info.st_dev, "inode": info.st_ino}
        if (not isinstance(record, dict) or type(record.get("schema_version")) is not int
                or type(record.get("device")) is not int or type(record.get("inode")) is not int
                or record != expected or digest != expected_sha256):
            raise ValueError("Worker operation lock binding changed")
        _lock_identity(parent, identifier, descriptor, guard=guard)
        guard(record_name)
        named = os.stat(record_name, dir_fd=parent, follow_symlinks=False)
        handle.seek(0)
        final_content = handle.read()
        after = os.fstat(handle.fileno())
        if (not os.path.samestat(named, after) or content != final_content
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("Worker operation lock binding changed")
    return record


def create(parent, identifier, descriptor, contract_sha256, *, journal, guard, verify_new):
    """Publish a lock identity before a new worker request; never retrofit one."""
    lock, anchor, record_name = names(identifier)
    if not isinstance(contract_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", contract_sha256) is None:
        raise ValueError("Invalid selected contract hash")
    for name in (lock, anchor, record_name):
        guard(name)
    verify_new()
    info = os.fstat(descriptor)
    named = os.stat(lock, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_nlink != 1 or not os.path.samestat(info, named)):
        raise ValueError("New worker operation lock cannot be verified")
    if journal.exists_at(parent, anchor) or journal.exists_at(parent, record_name):
        raise ValueError("Worker lock identity publication requires reconciliation")
    os.link(lock, anchor, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    os.fsync(parent)
    held = _lock_identity(parent, identifier, descriptor, guard=guard)
    record = {"schema_version": 1, "id": identifier, "lock": lock, "anchor": anchor,
              "contract_sha256": contract_sha256, "device": held.st_dev, "inode": held.st_ino}
    def before_link():
        verify_new()
        _lock_identity(parent, identifier, descriptor, guard=guard)
    journal.publish_at(parent, record_name, record, guard=guard, before_link=before_link)
    guard(record_name)
    _, digest = journal.read_at(parent, record_name)
    expected_digest = hashlib.sha256((json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode()).hexdigest()
    if digest != expected_digest:
        raise ValueError("Worker lock identity changed during publication")
    verify(parent, identifier, descriptor, digest, contract_sha256, journal=journal, guard=guard)
    verify_new()
    return digest
