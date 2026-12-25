"""Bound the new receipt framing while retaining legacy bootstrap output."""

import importlib.util
import json
from pathlib import Path
import unittest


path = Path(__file__).resolve().parents[2] / "lib" / "bootstrap_receipt.py"
spec = importlib.util.spec_from_file_location("test_bootstrap_receipt", path)
receipt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receipt)


class BootstrapReceiptTests(unittest.TestCase):
    def setUp(self):
        self.config = {"project": "/project", "workflow": "fix", "request": "Fix this",
                       "target_receipt_protocol": 1}
        self.target = {"schema_version": 1, "event": "bootstrap-target", "config_sha256": receipt.config_digest(self.config),
                       "contract_path": "/project/plans/.fix-runs/run/contract.json", "contract_sha256": "a" * 64,
                       "preparation_status": "existing-run"}

    def encoded(self, value):
        return (json.dumps(value, sort_keys=True) + "\n").encode()

    def test_receipt_survives_truncated_final_without_claiming_success(self):
        raw = self.encoded(self.target)
        for suffix in (b"", b'{"status": "run', b'{"reconciliation_required": tru'):
            with self.subTest(suffix=suffix):
                result = receipt.decode(raw + suffix, self.config)
                self.assertEqual(self.target, result["receipt"])
                self.assertIsNone(result["response"])
        response = {"status": "running", "contract_path": self.target["contract_path"]}
        self.assertEqual(response, receipt.decode(raw + self.encoded(response), self.config)["response"])
        self.assertEqual(response, receipt.decode(raw + self.encoded(response).rstrip(b"\n"), self.config)["response"])
        with self.assertRaises(ValueError):
            receipt.decode(raw + self.encoded({**response, "contract_path": "/other/contract.json"}).rstrip(b"\n"), self.config)

    def test_changed_request_or_target_and_ambiguous_frames_are_rejected(self):
        raw = self.encoded(self.target)
        for output in (b'', raw.rstrip(b'\n'), raw + b'{}\n', raw + raw,
                       raw + b'{"status":"running","status":"completed"}\n',
                       raw + b'{"status":"running","status":"completed"}',
                       raw + b'{"status":truX}',
                       raw + self.encoded({"status": "running", "contract_path": "/other/contract.json"})):
            with self.subTest(output=output), self.assertRaises(ValueError):
                receipt.decode(output, self.config)
        for target in ({**self.target, "contract_path": "/project/plans/.fix-runs/run/../other/contract.json"},
                       {**self.target, "contract_sha256": "b"}, {**self.target, "preparation_status": "unknown"}):
            with self.subTest(target=target), self.assertRaises(ValueError):
                receipt.decode(self.encoded(target), self.config)
        with self.assertRaises(ValueError):
            receipt.decode(raw, {**self.config, "request": "Different request"})

    def test_legacy_and_preparation_failure_responses_remain_supported(self):
        response = {"status": "blocked", "reason": "planner"}
        self.assertEqual(response, receipt.decode(self.encoded(response), self.config)["response"])
        legacy = {key: value for key, value in self.config.items() if key != "target_receipt_protocol"}
        self.assertEqual(response, receipt.decode(json.dumps(response).encode(), legacy)["response"])
        with self.assertRaises(ValueError):
            receipt.decode(self.encoded(response), {**self.config, "target_receipt_protocol": 2})
        with self.assertRaises(ValueError):
            receipt.decode(self.encoded({"status": "running", "contract_path": self.target["contract_path"]}), self.config)
        with self.assertRaises(ValueError):
            receipt.decode(self.encoded({"status": "running"}), self.config)


if __name__ == "__main__":
    unittest.main()
