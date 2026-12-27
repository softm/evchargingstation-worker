import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from server.collector import Collector
from server.client import Batch, CollectionError, iso

class DeltaWindow(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, tzinfo=timezone.utc)
        self.client = Mock()
        self.collector = Collector(self.client, output_dir=Path('.'), state_dir=Path('.'),
                                   adaptive_period=True, clock=lambda: self.now)
        self.old = dict(rows={}, statusCoverageAt=iso(self.now-timedelta(minutes=5)))
    def batch(self, elapsed):
        return Batch([], self.now, self.now+timedelta(seconds=elapsed), 0, 1)
    def test_short_window(self):
        self.client.fetch_all.return_value = self.batch(30)
        self.collector._delta(self.old)
        self.client.fetch_all.assert_called_once_with('getChargerStatus',period=7)
    def test_late_last_page_requires_complete_retry(self):
        self.client.fetch_all.side_effect = [self.batch(121), self.batch(170)]
        _, batch = self.collector._delta(self.old)
        self.assertEqual([x.kwargs['period'] for x in self.client.fetch_all.call_args_list],[7,10])
        self.assertEqual(batch.completed_at,self.now+timedelta(seconds=170))
    def test_uncovered_retry_fails(self):
        self.client.fetch_all.side_effect = [self.batch(122),self.batch(301)]
        with self.assertRaises(CollectionError) as failure:
            self.collector._delta(self.old)
        self.assertEqual(failure.exception.code,'STATUS_GAP')
    def test_expired_snapshot_never_opens_a_delta(self):
        self.old["statusCoverageAt"]=iso(self.now-timedelta(seconds=601))
        with self.assertRaises(CollectionError):self.collector._delta(self.old)
        self.client.fetch_all.assert_not_called()
