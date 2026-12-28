import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.cadence import delta, project, replay, trial, window
from server.client import Batch, CollectionError, iso


class Sim:
    def __init__(self, events):
        self.t = 0
        self.events = iter(events)
        self.start = datetime(2026, 12, 28, 3, tzinfo=timezone.utc)

    def now(self):
        return self.start + timedelta(seconds=self.t)

    def sleep(self, seconds):
        self.t += seconds

    def fetch_all(self, operation, period):
        start = self.now()
        delay, rows = next(self.events)
        self.t += delay
        if rows is None:
            raise CollectionError("NETWORK_ERROR", "test")
        return Batch(rows, start, self.now(), len(rows), 1)


def row(status, second):
    return dict(statId='A', chgerId='01', stat=status, statUpdDt='202612281200%02d' % second)


class CadenceTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.base = project([row('2', 0)])

    def simulate(self, events):
        c = Sim(events)
        return trial(c, self.path, self.base, 'one', iso(c.start-timedelta(seconds=5)),
                     slots=len(events), now=c.now, clock=lambda: c.t, sleep=c.sleep)

    def test_matched_early_detection_and_replay(self):
        report = self.simulate([(4, []), (3, [row('3', 20)]), (5, [row('3', 20)])])
        self.assertTrue(report['complete'])
        self.assertEqual(report['pairs'][0]['leadSeconds'], 32)
        self.assertEqual(report['pairs'][0]['confirmedEarlier'], 1)
        self.assertNotIn('statId', json.dumps(report))
        self.assertEqual(self.base, project([row('2', 0)]))
        for n in (30, 60):
            idx = json.loads((self.path/f'{n}.json').read_text())
            self.assertEqual(replay(self.path, idx), project([row('3', 20)]))
            idx['deltas'].pop(0)
            with self.assertRaisesRegex(CollectionError, 'PATCH_GAP'):
                replay(self.path, idx)

    def test_digest_protects_replay(self):
        self.simulate([(1, [])])
        (self.path/'60-1.json.gz').write_bytes(b'broken')
        with self.assertRaisesRegex(CollectionError, 'BAD_DIGEST'):
            replay(self.path, json.loads((self.path/'60.json').read_text()))

    def test_missed_intermediate_and_late_repair(self):
        report = self.simulate([(2, []), (2, [row('3', 21)]), (2, []),
                                (2, []), (2, [row('2', 52)])])
        self.assertFalse(report['complete'])
        self.assertEqual(report['samples'][2]['differentAtBoundary'], 1)
        self.assertEqual(report['samples'][4]['differentAtBoundary'], 0)

    def test_no_forward_clock_on_failed_or_partial_sample(self):
        report = self.simulate([(1, []), (3, None), (1, [row('3', 11)])])
        self.assertFalse(report['complete'])
        self.assertEqual(report['pairs'], [])
        self.assertEqual(report['samples'][2]['30']['statusChanges'], 1)

    def test_duplicate_and_regression(self):
        with self.assertRaisesRegex(CollectionError, 'DUPLICATE_STATUS'):
            project([row('2', 2)]*2)
        self.assertEqual(delta(project([row('3', 8)]), self.base), {})
        with self.assertRaisesRegex(CollectionError, 'STATUS_CONFLICT'):
            delta(self.base, project([row('3', 0)]))
        with self.assertRaisesRegex(CollectionError, 'BASE_REQUIRED'):
            delta({}, self.base)

    def test_windows_and_missed_slot(self):
        self.assertEqual([window(n) for n in (30, 60, 135, 590)], [2, 2, 3, 10])
        with self.assertRaisesRegex(CollectionError, 'BASE_REQUIRED'):
            window(600)
        r = self.simulate([(39, []), (3, []), (1, [])])
        self.assertEqual(r['samples'][1]['error'], 'SLOT_MISSED')
        self.assertEqual(r['samples'][2]['offset'], 60)
        self.assertFalse(r['complete'])
