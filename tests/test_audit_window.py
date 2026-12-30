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
