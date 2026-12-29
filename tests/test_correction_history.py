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

    def observe(self, slot, code, stamp=None, bridge=None, ok=True):
        audit = Observation(self.ctx['history'], slot)
        for source, state in [('primary', code), ('recovery', bridge)]:
            if state is None:
                continue
            instant = datetime(2026,12,29,10,tzinfo=timezone.utc)+timedelta(minutes=slot)
            values = [] if state == '-' else [dict(self.item, stat=state,
                statUpdDt=stamp or self.item['statUpdDt'], extra='not-retained')]
            batch = Batch(values, instant, instant+timedelta(seconds=3), len(values), 1)
            check_batch(self.folder,self.ctx['rows'],batch,iso(instant-timedelta(minutes=1)),audit,source)
        audit.finish(dict(ok=ok, error=None if ok else 'NETWORK_ERROR'))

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

    def test_partial_observation_cannot_certify(self):
        self.observe(288,'3',ok=False)
        self.observe(289,'3')
        self.observe(290,'3')
        self.assertEqual(counts(self.ctx['history']),{'insufficient':1})
