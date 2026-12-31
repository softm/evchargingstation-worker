"""The next three real observations must be able to see a boundary tie."""
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts.correction_history import Observation
from scripts.minute_day import collect_slot, summary
from server.client import Batch, CollectionError, iso
from server.collector import record_key


class AuditWindow(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.origin = datetime(2026, 12, 29, 14, 58, 10, tzinfo=timezone.utc)
        self.row = dict(statId='A', chgerId='23', stat='3', statUpdDt='20261229235610', busiId='AB')
        self.other = dict(self.row, statId='B', statUpdDt='20261229235810')
        self.ctx = dict(coverage=iso(self.origin-timedelta(minutes=1)),
                        rows={record_key(self.row): dict(self.row, stat='2'),
                              record_key(self.other): self.other})
        self.history = []
        self.periods = []

    def observe(self, minute, present=True):
        now = self.origin+timedelta(minutes=minute)
        def feed(operation, *, period):
            self.assertEqual(operation, 'getChargerStatus')
            self.periods.append(period)
            items = [dict(self.other, statUpdDt=(now+timedelta(hours=9)).strftime('%Y%m%d%H%M%S'))]
            if present and period >= minute+2:
                items.append(dict(self.row, _observedAt=iso(now+timedelta(seconds=1))))
            return Batch(items, now, now+timedelta(seconds=2), len(items), 1)

        client = Mock()
        client.fetch_all.side_effect = feed
        audit = Observation(self.history, 287+minute)
        sample = dict(ok=True)
        with patch('scripts.minute_day.utcnow', return_value=now):
            collect_slot(self.ctx, client, self.folder, time.time()+60, sample, audit)
        audit.finish(sample)
        return sample

    def test_three_primary_observations_across_handoff_without_extra_queries(self):
        first = self.observe(0)
        for minute in range(1, 5):
            self.observe(minute)
        self.assertEqual(self.periods, [2, 4, 5, 6, 2])
        event, = self.history
        self.assertEqual([c['result'] for c in event['checks']], ['confirmed']*3)
        self.assertEqual(event['verdict'], 'consistent_candidate')
        self.assertEqual(first['corrections'], 1)
        samples = [dict(first, slot=i, start=i*60, calls=1, corrections=int(i==0)) for i in range(1441)]
        self.assertFalse(summary(samples, 0)['passed'])

    def test_absence_remains_insufficient(self):
        for minute in range(4):
            self.observe(minute, present=minute != 2)
        self.assertEqual(self.history[0]['verdict'], 'insufficient')

    def test_wider_period_never_replaces_bridge(self):
        self.observe(0)
        self.ctx['coverage'] = iso(self.origin-timedelta(seconds=120))
        sample = self.observe(1)
        self.assertEqual(self.periods, [2, 4, 4])
        self.assertEqual(sample['recovery']['different'], 0)

    def test_expired_source_never_exceeds_ten_minutes_or_hides_gap(self):
        self.observe(0)
        self.history[0]['sourceTime'] = iso(self.origin-timedelta(minutes=12))
        self.ctx['coverage'] = self.history[0]['sourceTime']
        with self.assertRaisesRegex(CollectionError, 'STATUS_GAP'):
            self.observe(1, present=False)
        self.assertEqual(self.periods, [2, 2])
        self.assertEqual(len(self.ctx['breaks']), 1)

    def drift(self, *, used=4, age=60, remaining=45, replacement=None, error='MOVING_TOTAL'):
        from server.client import CallBudget
        self.observe(0)
        self.observe(1)
        self.observe(2)
        now = self.origin + timedelta(minutes=3)
        self.prior = self.ctx['coverage'] = iso(now - timedelta(seconds=age))
        self.client = Mock()
        self.client.budget = CallBudget(6, 6)
        for _ in range(used):
            self.client.budget.consume()
        self.client.fetch_all.side_effect = [
            CollectionError(error, error), CollectionError(error, error),
            replacement or Batch([dict(self.other, statUpdDt='20261230000110')],
                                 now, now+timedelta(seconds=2), 1, 1)]
        audit = Observation(self.history, 290)
        self.result = dict(ok=False, slot=290, calls=used, start=0)
        with patch('scripts.minute_day.utcnow', return_value=now):
            with self.assertRaises(CollectionError) as caught:
                collect_slot(self.ctx, self.client, self.folder, time.time()+remaining, self.result, audit)
        self.result['error'] = caught.exception.code
        audit.finish(self.result)
        return [call.kwargs['period'] for call in self.client.fetch_all.call_args_list]

    def test_moving_audit_recovers_national_coverage_but_never_certifies_the_slot(self):
        self.assertEqual(self.drift(), [6,6,2])
        self.assertEqual(self.result['discarded'], ['MOVING_TOTAL','MOVING_TOTAL'])
        self.assertEqual(self.result['error'], 'MOVING_TOTAL')
        self.assertEqual(self.result['recovery']['compared'], 1)
        self.assertEqual(self.result['recovery']['different'], 0)
        self.assertEqual(self.ctx['coverage'], iso(self.origin+timedelta(minutes=3)))
        event, = self.history
        self.assertEqual([c['result'] for c in event['checks']], ['confirmed','confirmed','failed'])
        self.assertEqual(event['verdict'], 'insufficient')

    def test_no_extra_read_without_time_quota_or_overlap(self):
        for options in [dict(used=6), dict(remaining=11), dict(age=121), dict(error='PAGE_MISMATCH')]:
            with self.subTest(options=options):
                case = AuditWindow()
                case.setUp()
                self.addCleanup(case.doCleanups)
                self.assertEqual(case.drift(**options), [6,6])
                self.assertEqual(case.ctx['coverage'], case.prior)

    def test_late_recovery_preserves_both_errors_and_checkpoint(self):
        self.assertEqual(self.drift(age=119), [6,6,2])
        self.assertEqual(self.result['error'], 'MOVING_TOTAL')
        self.assertEqual(self.result['recovery']['error'], 'STATUS_GAP')
        self.assertEqual(self.ctx['coverage'], self.prior)

    def inventory(self, *, error='INVALID_STATUS', age=180, replacement=None, used=2):
        from server.client import CallBudget
        self.observe(0)
        now = self.origin + timedelta(minutes=1)
        self.unknown = dict(self.row, statId='C',
                            statUpdDt=(now+timedelta(hours=9, seconds=-age)).strftime('%Y%m%d%H%M%S'))
        def batch(items, second):
            start = now+timedelta(seconds=second)
            return Batch(items, start, start+timedelta(seconds=1), len(items), 1)
        client = Mock()
        client.budget = CallBudget(6, 6)
        for _ in range(used):
            client.budget.consume()
        info = (batch([dict(self.unknown, delYn='N', statUpdDt='')], 2)
                if error == 'INVALID_STATUS' else CollectionError(error, error))
        client.fetch_all.side_effect = [batch([self.other, self.unknown], 0), info,
                                        batch(replacement or [self.other], 5)]
        audit = Observation(self.history, 288)
        self.result = dict(slot=288, ok=False)
        with patch('scripts.minute_day.utcnow', return_value=now), self.assertRaises(CollectionError) as e:
            collect_slot(self.ctx, client, self.folder, time.time()+60, self.result, audit)
        self.assertEqual(e.exception.code, error)
        self.result['error'] = error
        audit.finish(self.result)
        self.assertEqual(self.result['partial']['compared'], 1)
        self.assertEqual(self.ctx['inventoryHistory'][0]['batchError'], error)
        self.assertNotIn(record_key(self.unknown), self.ctx['rows'])
        self.assertEqual(self.history[0]['checks'][0]['result'], 'failed')
        return [(c.args[0], c.kwargs.get('period')) for c in client.fetch_all.call_args_list]

    def test_only_old_unknown_can_trigger_separate_complete_read(self):
        self.assertEqual(self.inventory(), [('getChargerStatus', 4), ('getChargerInfo', None),
                                            ('getChargerStatus', 2)])
        self.assertEqual(self.result['inventoryIssue'], 'missingTime')
        self.assertEqual(self.result['recovery']['different'], 0)
        self.assertEqual(self.ctx['coverage'], iso(self.origin+timedelta(seconds=65)))
        self.assertFalse(self.result['ok'])

    def test_inventory_reset_kept_even_after_recovery(self):
        self.assertEqual(len(self.inventory(error='NETWORK_ERROR')), 3)
        self.assertEqual(self.result['recovery']['reason'], 'NETWORK_ERROR')
        self.assertEqual(self.result['recovery']['compared'], 1)
        self.assertIsNone(self.ctx['inventoryHistory'][0]['inventory'])

    def test_recent_unknown_stops_recovery(self):
        self.assertEqual(len(self.inventory(age=120)), 2)
        self.assertEqual(self.result['recoveryBlocked'], 'UNRESOLVED_CHARGER')
        self.assertEqual(self.ctx['coverage'], iso(self.origin))

    def test_no_extra_inventory_or_skipping_recent_row(self):
        for replacement, code in (([dict(self.other, statId='C')], 'UNRESOLVED_CHARGER'),
                                  ([self.row], 'STATUS_GAP'),
                                  ([dict(self.other, stat='2')], 'STATUS_MISMATCH'),
                                  ([dict(self.other, busiId='XY')], 'ID_COLLISION')):
            with self.subTest(code=code):
                case = AuditWindow()
                case.setUp()
                self.addCleanup(case.doCleanups)
                self.assertEqual(len(case.inventory(replacement=replacement)), 3)
                self.assertEqual(case.result['recovery']['error'], code)
                self.assertEqual(case.ctx['coverage'], iso(case.origin))

    def test_inventory_recovery_respects_six_attempt_ceiling(self):
        self.assertEqual(len(self.inventory(used=6)), 2)
        self.assertEqual(self.result['recoveryBlocked'], 'RUN_BUDGET_EXCEEDED')
        self.assertEqual(self.ctx['coverage'], iso(self.origin))

    def test_long_trace_keeps_raw_sample_and_safe_live_details(self):
        import io
        import json
        from contextlib import redirect_stdout
        from scripts.minute_day import log_sample
        self.inventory()
        self.result.update(calls=6, retries=1, requests=[dict(start=1, finish=2)]*50)
        output = io.StringIO()
        with redirect_stdout(output):
            log_sample(self.result)
        sample, primary, recovery = output.getvalue().splitlines()
        self.assertEqual(json.loads(sample.removeprefix('EV shadow sample ')), self.result)
        for line in (primary, recovery):
            self.assertLess(len(line), 950)
            self.assertNotIn('requests', line)
            self.assertNotIn('statId', line)
        self.assertEqual(json.loads(primary.removeprefix('EV shadow detail '))['error'], 'INVALID_STATUS')
        self.assertEqual(json.loads(recovery.removeprefix('EV shadow detail '))['different'], 0)

    def page_resets(self, stage='headers', remaining=21, limit=6):
        import io
        import json
        from scripts.status_recovery import ShadowClient
        from server.client import CallBudget
        self.observe(0)
        self.observe(1)
        now = self.origin + timedelta(minutes=2)
        self.prior = self.ctx['coverage']
        def opener(request, timeout):
            n = client.budget.used
            if n in (4, 5):
                error = ConnectionResetError()
                error.ev_stage = stage
                raise error
            page, total = {1:(1,11), 2:(2,12), 3:(1,11), 6:(1,1)}[n]
            items = [self.other] if n == 6 else [self.row]*10
            return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=page, totalCount=total,
                                               items=dict(item=items))).encode())
        client = ShadowClient('test', page_size=10, status_page_size=10, retries=1,
                              clock=lambda:now, opener=opener, sleeper=lambda _:None,
                              budget=CallBudget(limit, limit))
        client.request_trace = []
        self.result = dict(slot=289, ok=False, requests=client.request_trace)
        audit = Observation(self.history, 289)
        with patch('scripts.minute_day.utcnow', return_value=now), self.assertRaises(CollectionError) as exc:
            collect_slot(self.ctx, client, self.folder, time.time()+remaining, self.result, audit)
        self.assertEqual(exc.exception.code, 'NETWORK_ERROR')
        self.result.update(error=exc.exception.code, calls=client.budget.used, retries=client.budget.retries)
        audit.finish(self.result)
        self.assertEqual(self.history[0]['checks'][-1]['result'], 'failed')
        self.assertEqual(self.result['discarded'], ['MOVING_TOTAL'])
        self.assertEqual(self.result['retries'], 1)
        return [(row['period'], row['page']) for row in client.request_trace]

    def test_extended_reread_two_header_resets_preserve_failure_and_recover(self):
        self.assertEqual(self.page_resets(), [(5,1),(5,2),(5,1),(5,2),(5,2),(2,1)])
        self.assertEqual(self.result['recovery']['reason'], 'NETWORK_ERROR')
        self.assertEqual(self.result['recovery']['compared'], 1)
        self.assertEqual(self.ctx['coverage'], iso(self.origin+timedelta(minutes=2)))
        self.assertFalse(self.result['ok'])

    def test_reset_recovery_does_not_spend_without_evidence_or_headroom(self):
        for options in (dict(stage='request'), dict(limit=5), dict(remaining=11)):
            with self.subTest(options=options):
                case = AuditWindow()
                case.setUp()
                self.addCleanup(case.doCleanups)
                self.assertEqual(len(case.page_resets(**options)), 5)
                self.assertNotIn('recovery', case.result)
                self.assertEqual(case.ctx['coverage'], case.prior)

    def test_adjacent_header_resets_and_drift_keep_both_failed_observations(self):
        # Audit #6, slots 205 and 206. Retain the first recovery checkpoint,
        # not the old pre-reset one, for the following minute's short read.
        self.page_resets()
        first = self.result
        now = self.origin + timedelta(minutes=3)
        from server.client import CallBudget
        client = Mock()
        client.budget = CallBudget(6, 6)
        def feed(operation, *, period):
            client.budget.consume(operation)
            if period == 6:
                client.budget.consume(operation)
                raise CollectionError('MOVING_TOTAL', 'drift')
            self.assertEqual(period, 2)
            start = now+timedelta(seconds=27)
            return Batch([self.other], start, start+timedelta(seconds=2), 1, 1)
        client.fetch_all.side_effect = feed
        audit = Observation(self.history, 290)
        second = dict(slot=290, ok=False)
        with patch('scripts.minute_day.utcnow', return_value=now), self.assertRaises(CollectionError) as exc:
            collect_slot(self.ctx, client, self.folder, time.time()+60, second, audit)
        second.update(error=exc.exception.code, calls=client.budget.used)
        audit.finish(second)
        self.assertEqual([s['calls'] for s in (first, second)], [6,5])
        self.assertEqual([s['error'] for s in (first, second)], ['NETWORK_ERROR','MOVING_TOTAL'])
        self.assertEqual([s['recovery']['different'] for s in (first, second)], [0,0])
        self.assertEqual(self.ctx['coverage'], iso(now+timedelta(seconds=27)))
        self.assertEqual([x['result'] for x in self.history[0]['checks']], ['confirmed','failed','failed'])
        self.assertEqual(self.history[0]['verdict'], 'insufficient')
