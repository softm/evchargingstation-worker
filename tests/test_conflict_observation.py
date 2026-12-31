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

    def test_unchanged_count_distinguishes_replacement_from_absent_or_observed(self):
        from copy import deepcopy
        from unittest.mock import Mock
        from scripts.shadow import conflict_counts
        from server.collector import Collector, timestamp

        now = datetime(2026, 12, 31, 10, 40, tzinfo=timezone.utc)
        def row(station, held=True):
            item = dict(statId=station, chgerId='01', busiId='OP', stat='2',
                        statUpdDt='20261231193800', _observedAt='2026-12-31T10:38:00Z')
            if held:
                item['_statusConflict'] = dict(owner='OP', stamp=timestamp(item['statUpdDt']))
            return item
        records = [row('absent-id'), row('same-id'), row('cleared-id'), row('new-id', False)]
        old = dict(statusCoverageAt='2026-12-31T10:36:00Z', rows={record_key(x): x for x in records})
        original = deepcopy(old)
        items = [dict(row(station, False), stat=code, statUpdDt=stamp,
                      _observedAt='2026-12-31T10:40:00Z')
                 for station, code, stamp in [('same-id','2','20261231193800'),
                                              ('cleared-id','3','20261231193900'),
                                              ('new-id','3','20261231193800')]]
        client = Mock()
        client.fetch_all.return_value = Batch(items, now, now, 3, 1)
        collector = Collector(client, output_dir='.', state_dir='.')
        updated, batch = collector._delta(old)
        saved = deepcopy(updated)
        self.assertEqual(conflict_counts(old, updated, batch),
                         dict(before=3, added=1, cleared=1, renewed=0, absent=1, observed=1, after=3))
        self.assertEqual(old, original)
        self.assertEqual(updated, saved)
        client.fetch_all.assert_called_once()

    def test_delta_diagnostic_is_aggregate_and_does_not_block_comparison(self):
        from unittest.mock import patch
        from scripts.shadow import ComparisonCollector
        from server.collector import Collector
        now = datetime(2026, 12, 31, 10, 40, tzinfo=timezone.utc)
        item = dict(statId='private-id', chgerId='01', _statusConflict=dict(stamp='old'))
        key = record_key(item)
        old = dict(rows={key:item})
        state = dict(rows={key:dict(item, _statusConflict=dict(stamp='new'))})
        batch = Batch([item, item], now, now, 2, 1)
        collector = ComparisonCollector(None, output_dir='.', state_dir='.')
        with patch.object(Collector, '_delta', return_value=(state,batch)), \
                patch('scripts.shadow.atomic_json') as write, patch('builtins.print') as log:
            self.assertEqual(collector._delta(old), (state, batch))
            self.assertIn('"renewed": 1', log.call_args.args[1])
            self.assertNotIn('private-id', str(log.call_args))
            with patch('scripts.shadow.conflict_counts', side_effect=KeyError('private-id')):
                self.assertEqual(collector._delta(old), (state, batch))
            self.assertNotIn('private-id', str(log.call_args))
            self.assertEqual(write.call_count, 2)
