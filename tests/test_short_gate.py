from unittest import TestCase
from scripts.minute_day import short_pass

class ShortGate(TestCase):
    def test_only_clean_complete_probe_opens_day(self):
        report = dict(attempted=5, successful=5, invalid=[], coverageBreaks=0,
                      brokenIntervals=0, corrections=0, baseConflicts=0,
                      baseRegressions=0, unverifiedInventoryEvents=0,
                      requestErrors=0, requestTimingOK=True)
        self.assertTrue(short_pass(report))
        for key in report:
            self.assertFalse(short_pass(dict(report, **{key: 0 if report[key] else 1})), key)
