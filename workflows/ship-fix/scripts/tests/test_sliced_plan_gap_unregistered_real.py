"""An unregistered author file is reported without silently claiming it."""

import unittest
from test_sliced_plan_gap_reproduction import SlicedPlanGapReproduction


class SlicedPlanGapUnregisteredTests(SlicedPlanGapReproduction):
    def test_active_author_reports_unregistered_file(self):
        self.unregistered_work = True
        self.test_sliced_plan_gap_currently_stops_after_checker()

    def test_completed_author_reports_unregistered_file(self):
        self.unregistered_work = "completed"
        self.test_sliced_plan_gap_currently_stops_after_checker()


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(SlicedPlanGapUnregisteredTests(name) for name in
        ("test_active_author_reports_unregistered_file", "test_completed_author_reports_unregistered_file"))
