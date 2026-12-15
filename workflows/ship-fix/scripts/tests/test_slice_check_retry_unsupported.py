"""A failed check cannot mask an unsupported check during autonomous retry."""

import unittest

import test_autonomous_slice_implementation as implementation


class SliceCheckRetryUnsupportedTests(implementation.AutonomousSliceImplementationTests):
    def exercise_mixed_failure(self, technical_retries):
        extra = dict(self.c["pre_review_checks"]["api"][0])
        extra["id"] = "early.unsupported"
        extra["kind"] = "static"
        extra.pop("command", None)
        extra.pop("argv", None)
        self.c["pre_review_checks"]["api"].append(extra)
        args, _ = self.prepare_run(check_code="raise SystemExit(4)", technical_retries=technical_retries)
        self.assertEqual("implemented", self.run_step(implementation.auto, args)["status"])
        result = self.run_step(implementation.slice_checks, (self.project, self.contract, "api", "a"))
        self.assertEqual("blocked", result["status"], result)
        self.assertEqual(0, result["technical_retries_used"])
        self.assertEqual("failed", result["checks"]["early.tests"]["status"])
        self.assertEqual("unsupported", result["checks"]["early.unsupported"]["status"])
        self.assertEqual([], result["repairable_failures"])

    def test_mixed_failure_does_not_authorize_retry(self):
        self.exercise_mixed_failure(1)

    def test_mixed_failure_does_not_authorize_repair_without_retries(self):
        self.exercise_mixed_failure(0)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SliceCheckRetryUnsupportedTests(name) for name in (
        "test_mixed_failure_does_not_authorize_retry", "test_mixed_failure_does_not_authorize_repair_without_retries"))
