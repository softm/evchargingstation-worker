import unittest
from datetime import datetime, timezone
from scripts.shadow import comparison
from server.client import Batch
from server.collector import record_key


class ConflictObservationTest(unittest.TestCase):
    def test_per_row_observation_is_not_overwritten_by_batch_time(self):
        now = datetime(2026, 12, 28, 15, 50, tzinfo=timezone.utc)
        first = dict(statId='TEST', chgerId='01', stat='2', statUpdDt='20261229004410',
                     _observedAt='2026-12-28T15:49:51Z', address='omit')
        last = dict(first, stat='3', _observedAt='2026-12-28T15:49:56Z')
        key = record_key(first)
        data = comparison({'rows': {key: first}}, {'rows': {key: last}},
                          Batch([first, last], now, now, 2, 1))
        self.assertEqual([r['observedAt'] for r in data['input']],
                         [first['_observedAt'], last['_observedAt']])
        self.assertNotIn('address', data['input'][0])
