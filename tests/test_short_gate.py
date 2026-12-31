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

    def test_preflight_no_request_and_no_credentials(self):
        from scripts import probe_ready
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp, patch.object(probe_ready, 'HTTPSConnection') as factory:
            path = Path(tmp)/'outputs'
            with patch.dict('os.environ', GITHUB_OUTPUT=str(path)):
                self.assertEqual(probe_ready.main(), 0)
                self.assertFalse(path.exists())
                factory.return_value.connect.side_effect = TimeoutError()
                self.assertEqual(probe_ready.main(), 1)
                self.assertEqual(path.read_text(), 'unavailable=true\n')
                factory.return_value.request.assert_not_called()
                self.assertEqual(factory.return_value.close.call_count, 2)
