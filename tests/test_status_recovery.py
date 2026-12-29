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
