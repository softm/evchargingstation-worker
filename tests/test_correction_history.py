import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.correction_history import Observation, counts
from scripts.minute_day import check_batch, read, save
from server.client import Batch, iso
from server.collector import record_key


class HistoryTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.item = dict(statId='A', chgerId='01', stat='2', statUpdDt='20261229190000', busiId='XP')
        self.ctx = dict(rows={record_key(self.item):self.item}, history=[])
        self.observe(287, '3')

    def observe(self, slot, code, stamp=None, bridge=None, ok=True, page_second=1, bridge_stamp=None, **metrics):
        audit = Observation(self.ctx['history'], slot)
        for source, state in [('primary', code), ('recovery', bridge)]:
            if state is None:
                continue
            instant = datetime(2026,12,29,10,tzinfo=timezone.utc)+timedelta(minutes=slot)
            values = [] if state == '-' else [dict(self.item, stat=state,
                statUpdDt=(bridge_stamp if source == 'recovery' else None) or stamp or self.item['statUpdDt'],
                extra='not-retained')]
            if values and page_second is not None:
                values[0]['_observedAt'] = iso(instant+timedelta(seconds=page_second))
            batch = Batch(values, instant, instant+timedelta(seconds=3), len(values), 1)
            check_batch(self.folder,self.ctx['rows'],batch,iso(instant-timedelta(minutes=1)),audit,source)
        audit.finish(dict(ok=ok, error=None if ok else 'NETWORK_ERROR', **metrics))
        return audit

    def test_handoff_and_whitelist(self):
        digest = save(self.folder,'checkpoint.gz',self.ctx)
        self.ctx = read(self.folder,digest)
        self.observe(288,'3',bridge='3')
        self.observe(289,'3')
        self.assertEqual(counts(self.ctx['history']), {'pending':1})
        self.observe(290,'3')
        self.observe(291,'3')
        event, = self.ctx['history']
        self.assertEqual([c['slot'] for c in event['checks']], [288,289,290])
        self.assertEqual(event['verdict'],'consistent_candidate')
        self.assertEqual([event[k] for k in ['statId','chgerId','before','after','sourceTime']],
                         ['A','01','2','3','2026-12-29T10:00:00Z'])
        self.assertNotIn('not-retained',json.dumps(event))

    def test_reversal_reopens_as_independent_event(self):
        self.observe(288,'2')
        self.observe(289,'2')
        self.observe(290,'2')
        self.assertEqual(counts(self.ctx['history']), {'conflict':1,'pending':1})

    def test_absent_failed_newer_are_not_confirmations(self):
        self.observe(288,'-',bridge='3')
        self.observe(289,None,ok=False)
        self.observe(290,'3',stamp='20261229190002')
        e, = self.ctx['history']
        self.assertEqual([c['result'] for c in e['checks']],['absent','failed','superseded'])
        self.assertEqual(e['verdict'],'insufficient')

    def test_same_slot_recovery_cannot_hide_conflict(self):
        self.observe(288,'3',bridge='2')
        self.assertEqual(counts(self.ctx['history']),{'conflict':2})

    def test_unchanged_primary_still_contradicts_recovery(self):
        self.ctx['history'] = []
        self.observe(288, '3', bridge='2', page_second=None)
        self.assertEqual(counts(self.ctx['history']), {'conflict':1})
        self.assertIsNone(self.ctx['history'][0]['pageObservedAt'])

    def test_partial_observation_cannot_certify(self):
        self.observe(288,'3',ok=False)
        self.observe(289,'3')
        self.observe(290,'3')
        self.assertEqual(counts(self.ctx['history']),{'insufficient':1})

    def test_no_cached_operator_as_evidence(self):
        for missing in ('previous', 'origin'):
            with self.subTest(missing=missing):
                before = dict(self.item)
                change = dict(self.item, stat='3')
                if missing == 'previous':
                    before['busiId'] = ''
                else:
                    change.pop('busiId')
                self.ctx = dict(rows={record_key(before): before}, history=[])
                now = datetime(2026,12,29,14,47,tzinfo=timezone.utc)
                change['_observedAt'] = iso(now)
                audit = Observation(self.ctx['history'], 287)
                check_batch(self.folder, self.ctx['rows'], Batch([change], now, now, 1, 1),
                            iso(now-timedelta(minutes=1)), audit)
                audit.finish(dict(ok=True))
                for slot in range(288,291):
                    self.observe(slot, '3')
                event, = self.ctx['history']
                self.assertEqual(event['verdict'], 'insufficient')
                self.assertEqual(event['operator'], change.get('busiId', ''))
                self.assertEqual(event['previousOperator'], before.get('busiId', ''))
                self.assertEqual(self.ctx['rows'][record_key(before)]['busiId'], 'XP')

    def test_page_times_survive_handoff_and_absence(self):
        self.ctx['history'] = []
        other = dict(self.item, chgerId='02')
        self.ctx['rows'] = {record_key(r): r for r in (self.item, other)}
        for minute in range(4):
            now = datetime(2026,12,29,14,47,tzinfo=timezone.utc)+timedelta(minutes=minute)
            audit = Observation(self.ctx['history'], 287+minute)
            rows = [dict(other, _observedAt=iso(now+timedelta(seconds=9)))]
            if minute != 2:
                rows.insert(0, dict(self.item, stat='3', _observedAt=iso(now+timedelta(seconds=1))))
            batch = Batch(rows, now, now+timedelta(seconds=10), len(rows), len(rows))
            check_batch(self.folder, self.ctx['rows'], batch, iso(now-timedelta(minutes=1)), audit)
            audit.finish(dict(ok=True, period=4+minute, start=now.timestamp()))
            self.ctx = read(self.folder, save(self.folder,'checkpoint.gz',self.ctx))
        event, = self.ctx['history']
        self.assertEqual(event['pageObservedAt'], '2026-12-29T14:47:01Z')
        self.assertEqual(event['observedAt'], '2026-12-29T14:47:10Z')
        a, b, c = event['checks']
        self.assertEqual(a['observations'][0]['pageObservedAt'], '2026-12-29T14:48:01Z')
        self.assertEqual(c['observations'][0]['pageObservedAt'], '2026-12-29T14:50:01Z')
        self.assertEqual((b['period'], b['result'], b['observations']), (6,'absent',[]))
        self.assertEqual(event['verdict'], 'insufficient')

    def test_unverified_page_in_origin_or_followup(self):
        for slot, offset in [(287, None), (288, None), (289, -1), (290, 4)]:
            with self.subTest(slot=slot, offset=offset):
                self.ctx = dict(rows={record_key(self.item): self.item}, history=[])
                for i in range(287,291):
                    self.observe(i, '3', page_second=offset if i == slot else 1)
                event, = self.ctx['history']
                self.assertEqual(event['verdict'], 'insufficient')
                if slot > 287:
                    check = event['checks'][slot-288]
                    self.assertEqual(check['result'], 'unverified_page')
                    self.assertEqual(len(check['observations']), 1)

    def test_changed_bridge_time_is_not_a_confirmation(self):
        self.observe(288,'3')
        self.observe(289,'3')
        self.observe(290,'3',bridge='3',bridge_stamp='20261229190002')
        event, = self.ctx['history']
        self.assertEqual(event['verdict'], 'insufficient')
        last = event['checks'][-1]
        self.assertEqual(last['result'], 'superseded')
        self.assertEqual([r['source'] for r in last['observations']], ['primary', 'recovery'])

    def test_duplicate_slot_does_not_replace_missing_followup(self):
        for slot in (288,288,290):
            self.observe(slot,'3')
        event, = self.ctx['history']
        self.assertEqual(event['verdict'], 'insufficient')

    def test_replayed_inputs_cannot_certify_origin_or_any_followup(self):
        for metrics, issue in [
                (dict(discarded=['INCOMPLETE_PAGE']), 'primary.discarded'),
                (dict(recovery=dict(discarded=['MOVING_TOTAL'])), 'recovery.discarded'),
                (dict(retries=1), 'retry'),
                (dict(requests=[dict(kind='reset')]), 'request_error'),
                (dict(partial=dict(compared=1)), 'primary.partial')]:
            for slot in range(287,291):
                with self.subTest(slot=slot, issue=issue):
                    self.ctx = dict(rows={record_key(self.item): self.item}, history=[])
                    for i in range(287,291):
                        self.observe(i, '3', **(metrics if i == slot else {}))
                        if i == 288:
                            self.ctx = read(self.folder, save(self.folder,'checkpoint.gz',self.ctx))
                    event, = self.ctx['history']
                    self.assertEqual(event['verdict'], 'insufficient')
                    if slot == 287:
                        self.assertFalse(event['originOK'])
                        self.assertEqual(event['originIssues'], [issue])
                    else:
                        check = event['checks'][slot-288]
                        self.assertEqual(check['result'], 'unverified_input')
                        self.assertEqual(check['issues'], [issue])
                        self.assertEqual(check['observations'][0]['status'], '3')

    def test_retry_keeps_reversal_and_anonymous_check_counts(self):
        audit = self.observe(288, '2', retries=1)
        self.assertEqual(counts(self.ctx['history']), {'conflict':1,'pending':1})
        self.assertEqual(audit.check_counts(), {'conflict':1})
        audit = self.observe(289, '2', discarded=['MOVING_TOTAL'])
        self.assertEqual(audit.check_counts(), {'conflict':1, 'unverified_input':1})
