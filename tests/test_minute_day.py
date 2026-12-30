from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.minute_day import check_batch, summary, ceiling, LAST, RESERVE
from server.client import Batch, CollectionError, iso


class Verification(TestCase):
    def test_exact_day_and_broken_handoffs(self):
        samples = [dict(slot=i, ok=True, rows=1, compared=1, different=0,
                        calls=1, start=300+i*60) for i in range(LAST+1)]
        self.assertTrue(summary(samples, 300)['passed'])
        interrupted = summary(samples, 300, [['2026-12-31T06:30:00Z', '2026-12-31T06:41:00Z']])
        self.assertFalse(interrupted['passed'])
        self.assertEqual(interrupted['coverageBreaks'], 1)
        self.assertFalse(summary(samples[:-1], 300)['passed'])
        for patch in [dict(ok=False), dict(start=None), dict(start=300+288*60+2),
                      dict(different=1), dict(corrections=1), dict(compared=0), dict(slot=287)]:
            copy = samples.copy()
            copy[288] = dict(samples[288], **patch)
            self.assertFalse(summary(copy, 300)['passed'])

    def test_parallel_shadow_allowances(self):
        self.assertEqual(RESERVE, 1441 * (3 + 6 + 6))
        self.assertEqual(ceiling(30000, '2026-12-30'), 8385)

    def test_both_kst_days_only(self):
        for day in ['2026-12-29','2026-12-30']:
            self.assertEqual(ceiling(30000, day) + RESERVE, 30000)
        self.assertEqual(ceiling(30000, '2026-12-31'), 30000-2*1441*6)
        self.assertEqual(ceiling(30000, '2027-01-01'), 30000-1441*6)
        self.assertEqual(ceiling(30000, '2027-01-02'), 30000)

    def test_real_merger_and_replay(self):
        t = datetime(2026,12,29,3,tzinfo=timezone.utc)
        rows = {'A\x1f01': dict(statUpdDt='20261229115959', stat='2', busiId='AA')}
        def run(items, count):
            return check_batch(Path(folder), rows, Batch(items, t, t+timedelta(seconds=1),
                               count, 1), iso(t-timedelta(seconds=60)))
        item = dict(statId='A', chgerId='01', statUpdDt='20261229120000', stat='3', busiId='AA')
        with TemporaryDirectory() as folder:
            self.assertEqual(run([item], 1)['delta'], 1)
            self.assertEqual(run([dict(item, stat='2')], 1)['corrections'], 1)
            self.assertEqual(run([], 0)['compared'], 0)
            for items, n in [([item], 2), ([item, item], 2), ([dict(item, statId='B')], 1),
                             ([dict(item, busiId='XX')], 1)]:
                with self.assertRaises(CollectionError):
                    run(items, n)

    def test_replacement_feed_does_not_erase_discarded_input(self):
        from unittest.mock import Mock
        from scripts.minute_day import request_summary
        from scripts.status_recovery import complete_feed, DRIFT
        import time

        anchor = 1798698600
        def request(at):
            return dict(operation='getChargerStatus', page=1, attempt=1,
                        start=at, response=at+0.2, finish=at+0.3)
        samples = [dict(slot=i, ok=True, rows=1, compared=1, different=0, calls=1,
                        start=anchor+60*i, requests=[request(anchor+60*i)]) for i in range(LAST+1)]
        original = samples[288]
        now = datetime.fromtimestamp(original['start'], timezone.utc)
        row = dict(statId='A', chgerId='01', stat='3', statUpdDt='20261231190000', busiId='AA')
        replacement = Batch([row], now, now+timedelta(seconds=3), 1, 1)
        for code in sorted(DRIFT):
            for source in ('primary', 'recovery'):
                with self.subTest(code=code, source=source):
                    item = samples[288] = dict(original, requests=list(original['requests']))
                    metrics = item
                    if source == 'recovery':
                        metrics = item['recovery'] = dict(rows=1, compared=1, different=0)
                        item['requests'].append(request(item['start']+1))
                    client = Mock()
                    client.fetch_all.side_effect = [CollectionError(code, 'bad batch'), replacement]
                    self.assertIs(complete_feed(client, 3, time.time()+60, metrics), replacement)
                    item['requests'].append(request(item['start']+2))
                    item['calls'] = len(item['requests'])
                    self.assertEqual(metrics['discarded'], [code])
                    self.assertTrue(request_summary(samples, anchor, [{'next':288}])['requestTimingOK'])
                    report = summary(samples, anchor)
                    self.assertFalse(report['passed'])
                    self.assertEqual(report['invalid'], [288])
                    self.assertEqual(report['successful'], LAST+1)
                    self.assertEqual(report['discardedInputs'][source], {code:1})
