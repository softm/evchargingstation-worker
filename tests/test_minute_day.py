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
        self.assertEqual(ceiling(30000, '2027-01-01'), 30000-8310)
        self.assertEqual(ceiling(30000, '2027-01-02'), 30000-905*6-21)
        self.assertEqual(ceiling(30000, '2027-01-03'), 30000-1382*6)
        self.assertEqual(ceiling(30000, '2027-01-04'), 30000)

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

    def test_older_source_cannot_pass_even_when_both_mergers_agree(self):
        t = datetime(2026, 12, 31, 7, tzinfo=timezone.utc)
        anchor = t.timestamp() - 288*60
        samples = [dict(slot=i, ok=True, calls=1, start=anchor+i*60, rows=1,
                        compared=1, different=0) for i in range(LAST+1)]
        item = dict(statId='A', chgerId='01', statUpdDt='20261231155958', stat='3', busiId='AA')
        previous = dict(statUpdDt='20261231155959', stat='2', busiId='AA')
        rows = {'A\x1f01': previous.copy()}
        with TemporaryDirectory() as folder:
            for status in ('2', '3'):
                batch = Batch([dict(item, stat=status)], t, t+timedelta(seconds=1), 1, 1)
                result = check_batch(Path(folder), rows, batch, iso(t-timedelta(seconds=60)))
                self.assertEqual(rows['A\x1f01'], previous)
                self.assertEqual((result['different'], result['delta'], result['corrections']), (0, 0, 0))
                for source in ('primary', 'recovery'):
                    day = samples.copy()
                    metrics = result if source == 'primary' else {'recovery': result}
                    day[288] = dict(day[288], **metrics)
                    report = summary(day, anchor)
                    self.assertFalse(report['passed'])
                    self.assertEqual(report['invalid'], [288])
                    self.assertEqual(report['successful'], LAST+1)
                    self.assertEqual(report['sourceRegressions'][source], 1)
                    self.assertEqual(sum(report['sourceRegressions'].values()), 1)

    def test_undated_snapshot_cannot_certify_a_historical_code_change(self):
        from scripts.minute_day import checkpoint_row
        t = datetime(2026, 12, 31, 7, tzinfo=timezone.utc)
        anchor = t.timestamp() - 288*60
        samples = [dict(slot=i, ok=True, calls=1, start=anchor+i*60, rows=1,
                        compared=1, different=0) for i in range(LAST+1)]
        item = dict(statId='A', chgerId='01', statUpdDt='20261231155958', stat='3', busiId='AA')
        with TemporaryDirectory() as folder:
            for code, observed, expected in (
                    ('9', '2026-12-31T15:59:59+09:00', 1),
                    ('9', None, 1), ('9', 'invalid', 1),
                    ('3', '2026-12-31T06:59:59Z', 0),
                    ('9', '2026-12-31T06:59:58Z', 0),
                    ('9', '2026-12-31T06:59:57Z', 0)):
                old = dict(statUpdDt='', stat=code, busiId='AA', _observedAt=observed)
                result = check_batch(Path(folder), {'A\x1f01': checkpoint_row(old)},
                                     Batch([item], t, t+timedelta(seconds=1), 1, 1),
                                     iso(t-timedelta(seconds=60)))
                self.assertEqual((result['different'], result['sourceRegressions'],
                                  result['corrections']), (0, 0, 0))
                for source in ('primary', 'recovery'):
                    for metrics in (result, {'partial': result}):
                        day = samples.copy()
                        update = metrics if source == 'primary' else {'recovery': metrics}
                        day[288] = dict(day[288], **update)
                        report = summary(day, anchor)
                        self.assertEqual(report['passed'], not expected)
                        self.assertEqual(report['invalid'], [288] if expected else [])
                        self.assertEqual(report['undatedConflicts'][source], expected)
                        self.assertEqual(sum(report['undatedConflicts'].values()), expected)

    def test_new_inventory_fetched_after_status_is_not_a_prior_observation(self):
        from scripts.minute_day import ingest
        from unittest.mock import Mock
        import time

        t = datetime(2026, 12, 31, 7, tzinfo=timezone.utc)
        item = dict(statId='A', chgerId='01', statUpdDt='20261231155958', stat='3', busiId='AA')
        info = dict(item, statUpdDt='20261231160001', stat='2', delYn='N')
        client = Mock()
        client.fetch_all.return_value = Batch([info], t+timedelta(seconds=1), t+timedelta(seconds=2), 1, 1)
        ctx, metrics = {'rows': {}}, {}
        with TemporaryDirectory() as folder:
            ingest(ctx, client, Batch([item], t, t+timedelta(seconds=1), 1, 1), Path(folder),
                   time.time()+60, metrics, iso(t-timedelta(seconds=60)))
        self.assertEqual(metrics['sourceRegressions'], 0)
        self.assertEqual(ctx['rows']['A\x1f01']['statUpdDt'], info['statUpdDt'])

    def test_replacement_feed_does_not_erase_discarded_input(self):
        from unittest.mock import Mock
        from scripts.minute_day import request_summary, DATES, START_HOUR, KST
        from scripts.status_recovery import complete_feed, DRIFT
        import time

        anchor = datetime.fromisoformat(DATES[0]).replace(hour=START_HOUR, tzinfo=KST).timestamp()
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
