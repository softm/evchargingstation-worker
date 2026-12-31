import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts.minute_day import collect_slot
from scripts.status_recovery import ShadowClient, complete_feed
from server.client import Batch, CallBudget, CollectionError, OpenDataClient, Page, iso
from server.collector import record_key


class Recovery(TestCase):
    def setUp(self):
        self.t = datetime(2026,12,29,10,tzinfo=timezone.utc)
        self.a = dict(statId='A', chgerId='01', statUpdDt='20261229190000', stat='3', busiId='AA')
        self.b = dict(self.a, statId='B')
        self.ctx = dict(coverage=iso(self.t-timedelta(seconds=60)),
                        rows={record_key(self.a):dict(self.a, stat='2', statUpdDt='20261229185900')})
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.client = Mock()
        self.metrics = {}

    def batch(self, *items, total=None):
        return Batch(list(items), self.t, self.t+timedelta(seconds=2),
                     len(items) if total is None else total, 1)

    def collect(self, *responses):
        self.client.fetch_all.side_effect = responses
        with patch('scripts.minute_day.utcnow', return_value=self.t):
            collect_slot(self.ctx,self.client,self.path,time.time()+60,self.metrics)

    def test_discard_entire_moving_page_set(self):
        client = ShadowClient('test', page_size=10, status_page_size=10, budget=CallBudget(6,6))
        with patch.object(OpenDataClient, '_page', side_effect=[
                Page([self.b]*10,11,1),Page([],1,2),Page([self.a],1,1)]):
            out = complete_feed(client,2,time.time()+60,self.metrics)
        self.assertEqual(self.metrics['discarded'], ['MOVING_TOTAL'])
        self.assertEqual([r['statId'] for r in out.items], ['A'])

    def test_duplicate_and_short_pages_do_not_advance(self):
        prior = self.ctx['coverage']
        with self.assertRaisesRegex(CollectionError,'PAGE_MISMATCH'):
            self.collect(self.batch(self.a,self.a),self.batch(self.a,total=2))
        self.assertEqual(prior,self.ctx['coverage'])

    def test_resolve_by_station_and_exact_charger(self):
        self.collect(self.batch(self.a,self.b), self.batch(dict(self.b,delYn='N')))
        self.client.fetch_all.assert_called_with('getChargerInfo',statId='B')
        self.assertEqual(self.metrics['resolved'],1)
        self.assertEqual(self.metrics['compared'],2)
        self.assertIn(record_key(self.b),self.ctx['rows'])

    def test_never_invent_an_identity(self):
        prior = self.ctx['coverage']
        for patch_row in [dict(delYn='Y'),dict(busiId='BB'),dict(statId='C'),dict(chgerId='02')]:
            with self.assertRaises(CollectionError):
                self.collect(self.batch(self.a,self.b),self.batch(dict(dict(self.b,delYn='N'),**patch_row)))
            self.assertNotIn(record_key(self.b),self.ctx['rows'])
            self.assertEqual(self.metrics['partial']['compared'],1)
            self.assertEqual(self.ctx['coverage'],prior)

    def test_bridge_is_separate_and_verified(self):
        self.ctx['coverage']=iso(self.t-timedelta(seconds=180))
        self.collect(self.batch(self.a), self.batch(self.a))
        self.assertEqual([x.kwargs['period'] for x in self.client.fetch_all.call_args_list],[2,4])
        self.assertEqual(self.metrics['recovery']['different'],0)

    def test_expired_history_is_not_success(self):
        self.ctx['coverage']=iso(self.t-timedelta(seconds=601))
        with self.assertRaisesRegex(CollectionError,'STATUS_GAP'):
            self.collect(self.batch(self.a))
        self.assertEqual(len(self.ctx['breaks']),1)
        self.assertEqual(self.client.fetch_all.call_count,1)

    def test_inventory_precedes_expensive_bridge(self):
        self.ctx['coverage'] = iso(self.t-timedelta(seconds=180))
        self.collect(self.batch(self.a,self.b), self.batch(dict(self.b,delYn='N')),
                     self.batch(self.a,self.b))
        self.assertEqual([c.args[0] for c in self.client.fetch_all.call_args_list],
                         ['getChargerStatus', 'getChargerInfo', 'getChargerStatus'])
        self.assertEqual(self.metrics['resolved'], 1)
        self.assertEqual(self.metrics['recovery']['compared'], 2)
        self.assertEqual(self.metrics['recovery']['different'], 0)

    def test_invalid_inventory_does_not_spend_calls_on_unusable_bridge(self):
        prior = self.ctx['coverage'] = iso(self.t-timedelta(seconds=180))
        for status, stamp, issue in [('9','','missingTime'),('2','broken','invalidTime'),
                                      ('',self.a['statUpdDt'],'missingStatus')]:
            with self.subTest(issue=issue):
                self.client.reset_mock()
                self.metrics = {}
                with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
                    self.collect(self.batch(self.a,self.b),
                                 self.batch(dict(self.b,delYn='N',stat=status,statUpdDt=stamp)),
                                 CollectionError('RUN_BUDGET_EXCEEDED','no quota left'))
                self.assertEqual(self.metrics['inventoryIssue'],issue)
                self.assertEqual(self.client.fetch_all.call_count,2)
                self.assertEqual(self.metrics['unresolved'],1)
                self.assertEqual(self.metrics['partial']['compared'],1)
                self.assertEqual(self.ctx['coverage'],prior)
                self.assertNotIn(record_key(self.b),self.ctx['rows'])

    def test_missing_time_is_not_assigned_to_valid_or_unobserved_siblings(self):
        second = dict(self.b, chgerId='02')
        other = dict(self.b, statId='C')
        before = self.ctx['coverage']
        with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
            self.collect(self.batch(self.a, self.b, second, other),
                         self.batch(dict(self.b, delYn='N', stat='9', statUpdDt=''),
                                    dict(second, delYn='N')))
        self.assertEqual(self.client.fetch_all.call_count, 2)
        self.assertEqual(self.ctx['coverage'], before)
        self.assertEqual(list(self.ctx['rows']), [record_key(self.a)])
        self.assertEqual(self.metrics['unresolved'], 3)
        self.assertEqual(self.metrics['inventoryChecked'], 2)
        self.assertEqual(self.metrics['inventoryInvalid'], 1)
        self.assertNotIn('20261229', str(self.metrics))
        first, valid, unseen = [e['inventory'] for e in self.ctx['inventoryHistory']]
        self.assertEqual(first, dict(status='9', issue='missingTime', sourceTime=None,
                                     observedAt=iso(self.t+timedelta(seconds=2))))
        self.assertNotIn('issue', valid)
        self.assertEqual(valid['sourceTime'], iso(self.t))
        self.assertIsNone(unseen)

    def test_budget_exhaustion_during_bridge_keeps_primary_and_break(self):
        prior = self.ctx['coverage'] = iso(self.t-timedelta(seconds=180))
        with self.assertRaisesRegex(CollectionError,'RUN_BUDGET_EXCEEDED'):
            self.collect(self.batch(self.a,self.b), self.batch(dict(self.b,delYn='N')),
                         CollectionError('RUN_BUDGET_EXCEEDED','no quota left'))
        self.assertEqual(self.metrics['resolved'],1)
        self.assertEqual(self.metrics['recovery']['error'],'RUN_BUDGET_EXCEEDED')
        self.assertEqual(self.ctx['breaks'],[[prior,iso(self.t)]])
        self.assertEqual(self.ctx['coverage'],iso(self.t))

    def test_bridge_inventory_failure_keeps_old_coverage_and_error(self):
        prior = self.ctx['coverage'] = iso(self.t-timedelta(seconds=180))
        with self.assertRaisesRegex(CollectionError,'INVALID_STATUS'):
            self.collect(self.batch(self.a), self.batch(self.a,self.b),
                         self.batch(dict(self.b,delYn='N',statUpdDt='')))
        self.assertEqual(self.metrics['recovery']['error'],'INVALID_STATUS')
        self.assertEqual(self.metrics['recovery']['unresolved'],1)
        self.assertEqual(self.ctx['coverage'],prior)

    def test_six_attempts_reserve_identity_before_moving_total(self):
        self.ctx['coverage'] = iso(self.t-timedelta(seconds=180))
        budget = CallBudget(6,6)
        def feed(operation, **params):
            budget.consume(operation)
            if operation == 'getChargerInfo':
                return self.batch(dict(self.b, delYn='N'))
            if params['period'] == 2:
                return self.batch(self.a,self.b)
            # Two pages discarded, then a replacement requiring three pages.
            if budget.used <= 3:
                budget.consume(operation)
                raise CollectionError('MOVING_TOTAL','unstable count')
            budget.check_pages(2)
            for _ in range(2):
                budget.consume(operation)
            return self.batch(self.a,self.b)
        self.client.fetch_all.side_effect = feed
        with patch('scripts.minute_day.utcnow', return_value=self.t):
            with self.assertRaisesRegex(CollectionError,'RUN_BUDGET_EXCEEDED'):
                collect_slot(self.ctx,self.client,self.path,time.time()+60,self.metrics)
        self.assertLessEqual(budget.used,6)
        self.assertEqual(self.metrics['resolved'],1)
        self.assertEqual(self.metrics['recovery']['discarded'],['MOVING_TOTAL'])
        self.assertEqual(self.metrics['recovery']['error'],'RUN_BUDGET_EXCEEDED')
        self.assertEqual(len(self.ctx['breaks']),1)

    def test_inventory_evidence_survives_bridge_break_and_handoff(self):
        from scripts.cadence import read, save
        self.ctx['samples'] = [{} for _ in range(127)]
        invalid = self.batch(dict(self.b, delYn='N', statUpdDt=''))
        with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
            self.collect(self.batch(self.a, self.b), invalid)
        self.ctx['samples'].append(dict(ok=False))
        self.t += timedelta(minutes=1)
        self.metrics = {}
        with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
            self.collect(self.batch(self.a), self.batch(self.a, self.b), invalid)
        self.ctx['samples'].append(dict(ok=False))
        self.t += timedelta(minutes=1)
        self.metrics = {}
        drift = CollectionError('MOVING_TOTAL', 'unstable')
        with self.assertRaisesRegex(CollectionError, 'MOVING_TOTAL'):
            self.collect(self.batch(self.a), drift, drift)
        self.ctx['samples'].append(dict(ok=False))
        self.ctx = read(self.path, save(self.path, 'checkpoint.gz', self.ctx))
        events = self.ctx['inventoryHistory']
        self.assertEqual([(e['source'], e['slot']) for e in events], [('primary',127), ('recovery',128)])
        self.assertTrue(all(e['batchIssue']=='missingTime' and 'followup' not in e for e in events))
        self.assertEqual(len(self.ctx['breaks']), 1)
        self.t += timedelta(minutes=1)
        self.metrics = {}
        self.client.reset_mock()
        self.collect(self.batch(self.b), self.batch(dict(self.b, delYn='N')))
        self.assertEqual(self.client.fetch_all.call_count, 2)
        self.assertTrue(all(e['followup']['slot']==130 and e['batchError']=='INVALID_STATUS'
                            for e in events))
        self.assertEqual(self.ctx['samples'][127:], [dict(ok=False)]*3)

    def test_no_followup_for_different_owner_older_time_or_same_time_reversal(self):
        from scripts.minute_day import inventory_followup
        with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
            self.collect(self.batch(self.b), self.batch(dict(self.b, delYn='N', stat='')))
        for change in [dict(busiId='BB'), dict(statUpdDt='20261229185959'), dict(stat='2')]:
            row = dict(self.b, **change)
            inventory_followup(self.ctx, self.batch(row), {record_key(row): row}, 'primary')
            self.assertNotIn('followup', self.ctx['inventoryHistory'][0])

    def test_failed_subset_is_evidence_only_across_handoff(self):
        from scripts.cadence import read, save
        from scripts.correction_history import Observation
        from scripts.minute_day import summary
        key = record_key(self.a)
        for source in ('primary', 'recovery'):
            with self.subTest(source=source):
                self.client.reset_mock()
                original = dict(self.a, stat='2')
                other = dict(self.a, chgerId='02')
                prior = iso(self.t-timedelta(seconds=180 if source == 'recovery' else 60))
                self.ctx.update(rows={key: original, record_key(other): other}, coverage=prior,
                                samples=[], correctionHistory=[])
                # One known tie and one newer row alongside a new identity
                # whose official station lookup has no update time.
                newer = dict(other, stat='4', statUpdDt='20261229190001')
                failed = self.batch(dict(self.a, _observedAt=iso(self.t)), newer, self.b)
                invalid = self.batch(dict(self.b, delYn='N', statUpdDt=''))
                prefix = [self.batch(other)] if source == 'recovery' else []
                self.client.fetch_all.side_effect = [*prefix, failed, invalid]
                audit = Observation(self.ctx['correctionHistory'], 0)
                sample = dict(slot=0, ok=False, calls=len(prefix)+2, error='INVALID_STATUS')
                with patch('scripts.minute_day.utcnow', return_value=self.t):
                    with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
                        collect_slot(self.ctx, self.client, self.path, time.time()+60, sample, audit)
                audit.finish(sample)
                self.ctx['samples'].append(sample)
                restored = read(self.path, save(self.path, 'checkpoint.gz', self.ctx))
                event, = restored['correctionHistory']
                self.assertEqual((event['source'], event['before'], event['after'], event['originOK']),
                                 (source, '2', '3', False))
                self.assertEqual(restored['coverage'], prior)
                self.assertEqual(restored['rows'], {key: original, record_key(other): other})
                report = summary(restored['samples'], sample['start'])
                self.assertEqual(report['corrections'], 1)
                self.assertEqual(report['invalid'], [0])
                self.assertFalse(report['passed'])
                self.assertEqual(self.client.fetch_all.call_count, len(prefix)+2)

    def test_failed_bridge_preserves_primary_and_records_reversal(self):
        from scripts.correction_history import Observation, counts
        from scripts.minute_day import summary
        key = record_key(self.a)
        self.ctx['rows'][key] = dict(self.a, stat='2')
        self.ctx['coverage'] = iso(self.t-timedelta(seconds=180))
        audit = Observation([], 0)
        sample = dict(slot=0, ok=False, calls=3, error='INVALID_STATUS')
        self.client.fetch_all.side_effect = [
            self.batch(self.a), self.batch(dict(self.a, stat='2'), self.b),
            self.batch(dict(self.b, delYn='N', statUpdDt=''))]
        with patch('scripts.minute_day.utcnow', return_value=self.t):
            with self.assertRaisesRegex(CollectionError, 'INVALID_STATUS'):
                collect_slot(self.ctx, self.client, self.path, time.time()+60, sample, audit)
        audit.finish(sample)
        self.assertEqual(self.ctx['rows'][key]['stat'], '3')
        self.assertEqual(counts(audit.history), {'conflict': 2})
        report = summary([sample], sample['start'])
        self.assertEqual((report['corrections'], report['partialCorrections']), (2, 1))
        self.assertFalse(report['passed'])
