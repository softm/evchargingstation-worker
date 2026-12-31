import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.correction_history import Observation, base_conflicts, base_counts
from scripts.minute_day import check_batch, checkpoint_row, read, save
from server.client import Batch, iso
from server.collector import record_key


class BaseConflicts(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.now = datetime(2026, 12, 31, 7, tzinfo=timezone.utc)
        self.row = dict(statId='TEST', chgerId='01', stat='3', busiId='XP',
                        statUpdDt='20261231160000', addr='not-retained',
                        _statusConflict=dict(owner='XP', stamp=iso(self.now)))
        self.key = record_key(self.row)
        self.rows = {self.key: checkpoint_row(self.row)}
        self.baseline = base_conflicts({self.key: self.row, 'other': {}})

    def observe(self, slot, data=None, source='primary', ok=True, page=1, **metrics):
        start = self.now + timedelta(minutes=slot)
        audit = Observation([], slot, self.baseline)
        items = []
        if data is not None:
            item = dict(self.row, **data)
            del item['_statusConflict']
            if not item["busiId"]:
                del item["busiId"]
            if page is not None:
                item['_observedAt'] = iso(start+timedelta(seconds=page))
            items.append(item)
        batch = Batch(items, start, start+timedelta(seconds=3), len(items), 1)
        check_batch(self.folder, self.rows, batch, iso(start-timedelta(seconds=30)), audit, source)
        audit.finish(dict(ok=ok, **metrics))
        return audit.history

    def test_same_stamp_cannot_release_and_handoff_does_not_lose_hold(self):
        for slot in range(285, 288):
            self.assertEqual(self.observe(slot, {}), [])
        self.baseline = read(self.folder, save(self.folder, 'checkpoint.gz', self.baseline))
        self.assertEqual(self.baseline[self.key]['evidence']['repeat']['count'], 3)
        self.assertEqual(len(self.observe(288, dict(stat='2'))), 1)
        self.assertEqual(base_counts(self.baseline), dict(unseen=0, laterPrimary=0, reversal=1))
        self.observe(289, dict(stat='2', statUpdDt='20261231160001'))
        self.assertEqual(base_counts(self.baseline), dict(unseen=0, laterPrimary=1, reversal=1))
        event = self.baseline[self.key]
        self.assertEqual((event['status'], event['sourceTime']), ('3', iso(self.now)))
        raw = event['evidence']['later']['first']
        self.assertEqual((raw['slot'], raw['status'], raw['pageObservedAt']),
                         (289, '2', iso(self.now+timedelta(minutes=289, seconds=1))))
        self.assertNotIn('not-retained', json.dumps(event))

    def test_absent_partial_bridge_and_incomplete_evidence(self):
        self.observe(1)
        self.assertEqual(base_counts(self.baseline)['unseen'], 1)
        newer = dict(statUpdDt='20261231160001')
        self.observe(2, newer, ok=False)
        self.observe(3, newer, source='recovery')
        self.observe(4, dict(newer, busiId=''))
        self.observe(5, newer, page=None)
        self.observe(6, newer, page=4)
        self.observe(7, dict(statUpdDt='20261231155959'))
        evidence = self.baseline[self.key]['evidence']
        self.assertEqual({k: v['count'] for k, v in evidence.items()},
                         dict(failed=1, bridge=1, unverified_operator=1, unverified_page=2, older=1))
        self.assertEqual(base_counts(self.baseline)['laterPrimary'], 0)

    def test_undated_inventory_has_no_known_code_at_disputed_time(self):
        row = dict(self.row, statUpdDt='', stat='0')
        self.baseline = base_conflicts({self.key: row})
        self.observe(1, dict(stat='2'))
        self.assertIn('unknown_prior', self.baseline[self.key]['evidence'])
        self.assertEqual(base_counts(self.baseline)['reversal'], 0)

    def test_replayed_newer_is_not_clean_but_reversal_remains_visible(self):
        self.observe(1, dict(stat='2'), retries=1)
        self.observe(2, dict(statUpdDt='20261231160001'), discarded=['INCOMPLETE_PAGE'])
        self.assertEqual(base_counts(self.baseline), dict(unseen=0, laterPrimary=0, reversal=1))
        self.assertEqual(self.baseline[self.key]['evidence']['unverified_input']['count'], 1)
