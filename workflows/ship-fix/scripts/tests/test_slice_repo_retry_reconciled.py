"""Reconciliation paths must come from a verified retry chain."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

source = Path(__file__).resolve().parents[2] / "lib/slice_repo_repair_retry.py"
spec = importlib.util.spec_from_file_location("ship_test_repo_retry_reconciled", source)
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


class SliceRepoRetryReconciledTests(unittest.TestCase):
    def test_requires_verified_chain_before_reading_any_reconciliation(self):
        calls = []
        workflow = SimpleNamespace(guarded_load=lambda *args: calls.append(args))
        with patch.object(retry, "validate_chain", side_effect=ValueError("invalid history")):
            with self.assertRaisesRegex(ValueError, "invalid history"):
                retry.verified_paths("/run/contract.json", {}, "repo", "a", "/checkpoint", "a" * 64,
                                     {}, 1, "now", workflow=workflow)
        self.assertEqual([], calls)

    def test_collects_only_reconciliations_from_prior_boundaries(self):
        workflow = SimpleNamespace()
        def verify(*args, **kwargs):
            kwargs["details"].update(reconciled=["src/a.py"], recognized=[])
            return [], {}
        with patch.object(retry, "validate_chain", side_effect=verify) as validate:
            paths, recognized = retry.verified_paths("/run/contract.json", {}, "repo", "a", "/checkpoint", "a" * 64,
                                                     {}, 1, "now", workflow=workflow)
        self.assertEqual(["src/a.py"], paths)
        self.assertEqual([], recognized)
        validate.assert_called_once()
