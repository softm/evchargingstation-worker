import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.cadence import compare_reference, project, trial
from server.client import Batch, iso
from server.collector import record_key


class ReferenceTest(unittest.TestCase):
    def test_real_merger_against_both_streams_and_corruption(self):
        start = datetime(2026, 12, 28, tzinfo=timezone.utc)
        initial = dict(statId='A', chgerId='01', stat='2', statUpdDt='20261228085955')
        update = dict(initial, stat='3', statUpdDt='20261228090015')
        base = project([initial])
        snapshot = dict(statusCoverageAt=iso(start-timedelta(seconds=5)),
                        rows={record_key(initial): initial})

        class Feed:
            elapsed = 0

            def now(self):
                return start + timedelta(seconds=self.elapsed)

            def sleep(self, seconds):
                self.elapsed += seconds

            def fetch_all(self, operation, period):
                item = update if self.elapsed else initial
                return Batch([item], self.now(), self.now(), 1, 1)

        feed = Feed()
        with TemporaryDirectory() as tmp:
            report = trial(feed, Path(tmp), base, 'fixture', snapshot['statusCoverageAt'],
                           snapshot=snapshot, slots=3, clock=lambda: feed.elapsed,
                           now=feed.now, sleep=feed.sleep)
            self.assertTrue(report['complete'])
            for cadence in ('30', '60'):
                self.assertEqual(report['reference'][cadence], dict(compared=1, different=0))
            damaged = compare_reference(Path(tmp), snapshot, [feed.fetch_all('getChargerStatus', 2)], base)
            self.assertEqual(damaged, dict(compared=1, different=1))
            self.assertEqual(snapshot['rows'][record_key(initial)]['stat'], '2')

    def test_moving_total_never_publishes_and_keeps_original_diagnosis(self):
        start = datetime(2026, 12, 28, tzinfo=timezone.utc)

        class Moving:
            def fetch_all(self, operation, period):
                return Batch([], start, start, 1, 2)

        with TemporaryDirectory() as tmp:
            report = trial(Moving(), Path(tmp), {}, 'moving', iso(start-timedelta(seconds=1)),
                           slots=1, clock=lambda: 0, now=lambda: start, sleep=lambda _: None)
            self.assertFalse(report['complete'])
            self.assertFalse(report['replayed'])
            self.assertEqual(report['samples'][0]['error'], 'PAGE_MISMATCH')
            self.assertFalse((Path(tmp)/'60.json').exists())

    def test_equal_timestamp_correction_is_replayed_but_not_counted_as_a_transition(self):
        start = datetime(2026, 12, 28, tzinfo=timezone.utc)
        before = dict(statId='A', chgerId='01', stat='2', statUpdDt='20261228085955')
        snapshot = dict(statusCoverageAt=iso(start-timedelta(seconds=5)),
                        rows={record_key(before): before})

        class Feed:
            elapsed = 0

            def now(self):
                return start + timedelta(seconds=self.elapsed)

            def sleep(self, seconds):
                self.elapsed += seconds

            def fetch_all(self, operation, period):
                item = dict(before, stat='3') if self.elapsed else before
                return Batch([item], self.now(), self.now(), 1, 1)

        feed = Feed()
        with TemporaryDirectory() as tmp:
            report = trial(feed, Path(tmp), project([before]), 'fixture', snapshot['statusCoverageAt'],
                           snapshot=snapshot, slots=3, clock=lambda: feed.elapsed,
                           now=feed.now, sleep=feed.sleep)
            self.assertTrue(report['complete'])
            self.assertTrue(report['requiresReview'])
            self.assertEqual(report['sameTimestampCorrections'], {'30': 1, '60': 1})
            self.assertEqual(report['pairs'][0]['confirmedEarlier'], 0)
            self.assertEqual(report['pairs'][0]['earlierStatusChanges'], 0)
            self.assertEqual(report['samples'][1]['30']['delta'], 0)
            self.assertEqual(report['reference']['60']['different'], 0)
            self.assertEqual(snapshot['rows'][record_key(before)]['stat'], '2')
