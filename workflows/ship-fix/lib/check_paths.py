"""Map declared check IDs to safe, deterministic runner output paths."""

import hashlib
from pathlib import Path
import re


def prefix(out_dir, check_id):
    """Keep ordinary IDs compatible; isolate all other IDs in a hashed directory."""
    if not isinstance(check_id, str) or not check_id:
        raise ValueError("Check ID must be a nonempty string")
    if len(check_id) <= 120 and re.fullmatch(r"[A-Za-z0-9._-]+", check_id) and check_id not in {".", ".."}:
        return Path(out_dir) / check_id
    digest = hashlib.sha256(check_id.encode("utf-8", errors="surrogatepass")).hexdigest()
    return Path(out_dir) / "_encoded-checks" / digest / "check"


def artifact(out_dir, check_id, suffix):
    return Path(str(prefix(out_dir, check_id)) + suffix)
