import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from scripts.cadence import delta, project, replay, trial, window
from server.client import Batch, CollectionError, iso


class Sim:
    def __init__(self, events):
        self.t = 0
        self.events = iter(events)
        self.start = datetime(2026, 12, 28, 3, tzinfo=timezone.utc)

    def now(self):
        return self.start + timedelta(seconds=self.t)

    def sleep(self, seconds):
        self.t += seconds

    def fetch_all(self, operation, period):
        start = self.now()
        delay, rows = next(self.events)
        self.t += delay
        if rows is None:
            raise CollectionError("NETWORK_ERROR", "test")
        return Batch(rows, start, self.now(), len(rows), 1)


def row(status, second):
    return dict(statId='A', chgerId='01', stat=status, statUpdDt='202612281200%02d' % second)


class CadenceTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.base = project([row('2', 0)])

    def simulate(self, events):
        c = Sim(events)
        return trial(c, self.path, self.base, 'one', iso(c.start-timedelta(seconds=5)),
                     slots=len(events), now=c.now, clock=lambda: c.t, sleep=c.sleep)

    def test_matched_early_detection_and_replay(self):
        report = self.simulate([(4, []), (3, [row('3', 20)]), (5, [row('3', 20)])])
        self.assertTrue(report['complete'])
        self.assertEqual(report['pairs'][0]['leadSeconds'], 32)
        self.assertEqual(report['pairs'][0]['confirmedEarlier'], 1)
        self.assertNotIn('statId', json.dumps(report))
        self.assertEqual(self.base, project([row('2', 0)]))
        for n in (30, 60):
            idx = json.loads((self.path/f'{n}.json').read_text())
            self.assertEqual(replay(self.path, idx), project([row('3', 20)]))
            idx['deltas'].pop(0)
            with self.assertRaisesRegex(CollectionError, 'PATCH_GAP'):
                replay(self.path, idx)

    def test_digest_protects_replay(self):
        self.simulate([(1, [])])
        (self.path/'60-1.json.gz').write_bytes(b'broken')
        with self.assertRaisesRegex(CollectionError, 'BAD_DIGEST'):
            replay(self.path, json.loads((self.path/'60.json').read_text()))

    def test_missed_intermediate_and_late_repair(self):
        report = self.simulate([(2, []), (2, [row('3', 21)]), (2, []),
                                (2, []), (2, [row('2', 52)])])
        self.assertFalse(report['complete'])
        self.assertEqual(report['samples'][2]['differentAtBoundary'], 1)
        self.assertEqual(report['samples'][4]['differentAtBoundary'], 0)

    def test_no_forward_clock_on_failed_or_partial_sample(self):
        report = self.simulate([(1, []), (3, None), (1, [row('3', 11)])])
        self.assertFalse(report['complete'])
        self.assertEqual(report['pairs'], [])
        self.assertEqual(report['samples'][2]['30']['statusChanges'], 1)

    def test_duplicate_and_regression(self):
        with self.assertRaisesRegex(CollectionError, 'DUPLICATE_STATUS'):
            project([row('2', 2)]*2)
        self.assertEqual(delta(project([row('3', 8)]), self.base), {})
        with self.assertRaisesRegex(CollectionError, 'STATUS_CONFLICT'):
            delta(self.base, project([row('3', 0)]))
        with self.assertRaisesRegex(CollectionError, 'BASE_REQUIRED'):
            delta({}, self.base)

    def test_windows_and_missed_slot(self):
        self.assertEqual([window(n) for n in (30, 60, 135, 590)], [2, 2, 3, 10])
        with self.assertRaisesRegex(CollectionError, 'BASE_REQUIRED'):
            window(600)
        r = self.simulate([(39, []), (3, []), (1, [])])
        self.assertEqual(r['samples'][1]['error'], 'SLOT_MISSED')
        self.assertEqual(r['samples'][2]['offset'], 60)
        self.assertFalse(r['complete'])

    def test_replayed_state_matches_production_collector(self):
        from server.collector import Collector, record_key

        def sample(a, b):
            return [{**row('2', 0), **b, 'statId': 'B', 'busiId': 'op'},
                    {**row('2', 0), 'busiId': 'op', **a}]

        start = sample({}, {})
        self.base = project(start)
        events = [(1, sample(row('2', 1), {})),
                  (1, sample(row('3', 10), row('2', 8))),
                  (1, sample(row('3', 10), row('2', 8))),
                  (1, sample(row('2', 30), row('3', 25))),
                  (1, sample(row('2', 30), row('3', 25)))]
        report = self.simulate(events)
        self.assertTrue(report['complete'])
        self.assertEqual(report['pairs'][0]['confirmedEarlier'], 2)
        self.assertEqual(report['pairs'][0]['earlierStatusChanges'], 1)
        for cadence in (30, 60):
            client = Sim(events[::cadence//30])
            reference = Collector(client, output_dir=self.path, state_dir=self.path,
                                  clock=client.now)
            snapshot = dict(rows={record_key(x): x for x in start},
                            statusCoverageAt=iso(client.start-timedelta(seconds=5)))
            for client.t in range(0, 121, cadence):
                snapshot, _ = reference._delta(snapshot)
            index = json.loads((self.path / f'{cadence}.json').read_text())
            self.assertEqual(replay(self.path, index), project(snapshot['rows'].values()))

    def test_identity_conflict_and_changed_generation(self):
        old = project([{**row('2', 0), 'busiId': 'A'}])
        with self.assertRaisesRegex(CollectionError, 'ID_COLLISION'):
            delta(old, project([{**row('3', 1), 'busiId': 'B'}]))
        self.simulate([(1, []), (1, []), (1, [])])
        index = json.loads((self.path / '60.json').read_text())
        index['generation'] = 'another'
        with self.assertRaisesRegex(CollectionError, 'BAD_BASE'):
            replay(self.path, index)


class MinuteFiveTest(TestCase):
    def run_samples(self, events):
        from scripts.minute_five import collect
        sim = Sim(events)
        coverage = iso(sim.start-timedelta(seconds=5))
        original = row('2', 0)
        base = project([original])
        snapshot = dict(statusCoverageAt=coverage, rows={next(iter(base)): original})
        with TemporaryDirectory() as folder:
            return collect(sim, Path(folder), base, 'one', coverage, snapshot=snapshot,
                           now=sim.now, clock=lambda: sim.t, sleep=sim.sleep)

    def test_five_real_requests_without_drift(self):
        result = self.run_samples([(delay, [row('3', 12)]) for delay in (1, 9, 6, 2, 3)])
        self.assertEqual([s['offset'] for s in result['samples']], [0, 60, 120, 180, 240])
        self.assertTrue(result['complete'])
        self.assertFalse(result['published'])
        self.assertEqual(result['reference']['compared'], 1)

    def test_equal_timestamp_needs_review_and_matches_production_replay(self):
        result = self.run_samples([(1, [row(code, 0)]) for code in '33233'])
        self.assertTrue(result['requiresReview'])
        self.assertEqual(result['auditCounts'], {'conflict': 2, 'pending': 1})
        self.assertEqual(result['correctionHistory'][0]['statUpdDt'], '20261228120000')
        self.assertEqual([s['sameTimestampCorrections'] for s in result['samples']], [1, 0, 1, 1, 0])
        self.assertTrue(result['replayed'])
        self.assertEqual(result['reference']['different'], 0)
        self.assertFalse(result['published'])

    def test_network_outage_keeps_clock_and_rejects_incomplete_run(self):
        for slot in range(5):
            events = [(1, [row('3', 12)])] * 5
            events[slot] = (40, None)
            result = self.run_samples(events)
            self.assertFalse(result['complete'])
            self.assertEqual(result['samples'][slot]['error'], 'NETWORK_ERROR')
            self.assertEqual([s['offset'] for s in result['samples']], [0, 60, 120, 180, 240])
            self.assertTrue(result['replayed'])
        self.assertFalse(self.run_samples([(40, None)] * 5)['replayed'])

    def test_overrun_stops_early(self):
        for event, code in [((61, []), 'SLOT_OVERRUN')]:
            result = self.run_samples([event])
            self.assertFalse(result['complete'])
            self.assertEqual(result['samples'][0]['error'], code)

    def test_minute_trial_only_forwarded_on_requested_retry(self):
        from scripts.next_collection import successor
        for retry, requested in [(True, True), (True, False), (False, True)]:
            posts = []
            def api(path, *args):
                if path.endswith('/dispatches'):
                    posts.append(args)
                return json.dumps(dict(state='active', workflow_runs=[dict(id=1, status='in_progress')]))
            successor('2026-12-28T03:00:00Z', 1, now=lambda: 1800000000,
                      sleep=lambda _: None, api=api, retry=retry, minute_five=requested)
            self.assertEqual('inputs[minute_five]=true' in posts[0], retry and requested)
