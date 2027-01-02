import io
from datetime import datetime, timedelta
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from scripts import minute_day as day
from server.client import CollectionError


class Rotation(TestCase):
    def simulate(self, failures, corrupt=False, exhausted=(), regressed=0, conflicts=0, missed=()):
        start = datetime.fromisoformat(day.DATES[0]).replace(hour=day.START_HOUR, tzinfo=day.KST)
        seen = []
        def observe(ctx, slot, *_):
            seen.append(slot)
            error = failures.get(slot)
            if slot in missed:
                return dict(slot=slot, calls=0, ok=False, error='SLOT_MISSED', kst=day.DATES[0])
            result = dict(slot=slot, start=ctx['anchor']+slot*60, calls=2 if error else 1,
                          ok=not error, rows=1, compared=1, different=0, kst=day.DATES[0])
            start = result['start']
            result['requests'] = [dict(start=start, response=start+1, finish=start+1,
                                      operation='getChargerStatus', page=1, attempt=1)]
            if error:
                result['requests'].append(dict(start=start+2, finish=start+3, kind='timeout'))
                result['error'] = error
                result['connectExhausted'] = slot in exhausted
            return result

        with TemporaryDirectory() as tmp, patch.dict(os.environ, dict(
                GITHUB_RUN_ATTEMPT='1', GITHUB_SHA='abc', GITHUB_RUN_ID='123',
                GITHUB_OUTPUT='output', DAY_LIMIT='30000', DATA_GO_KR_SERVICE_KEY='test')), \
                patch.object(day, 'initial', return_value=dict(
                    coverage=start.isoformat(), samples=[], rows={}, baseRegressions=regressed,
                    baseConflicts=conflicts, run='123', sha='abc', generation='base')), \
                patch.object(day.time, 'time', return_value=start.timestamp()), patch.object(day, 'sample', observe), redirect_stdout(io.StringIO()):
            old = os.getcwd()
            try:
                os.chdir(tmp)
                for part in range(day.SEGMENTS):
                    os.environ['GITHUB_JOB'] = 's'+str(part)
                    rc = day.main()
                    if Path('minute-day.json').exists():
                        break
                    os.environ['PREVIOUS'] = 'bad' if corrupt else Path('output').read_text().splitlines()[-1].split('=')[1]
                data = json.loads(Path('minute-day.json').read_bytes())
                self.assertEqual(seen, list(range(1441)))
                self.assertEqual(rc, int(bool(failures or regressed or conflicts)))
                self.assertEqual(data['summary']['passed'], not (failures or regressed or conflicts))
                self.assertEqual(data['summary']['baseConflicts'], conflicts)
                self.assertEqual(data['summary']['baseRegressions'], regressed)
                self.assertEqual(data['summary']['invalid'], sorted(failures))
                for index in missed:
                    self.assertEqual(data['samples'][index]['calls'], 0)
                    self.assertNotIn('start', data['samples'][index])
                return [h['next'] for h in data['handoffs'] if h['cause']=='network']
            finally:
                os.chdir(old)

    def test_stale_baseline(self):
        coverage = '2026-12-31T17:00:00Z'
        start = datetime.fromisoformat(coverage.replace('Z', '+00:00')).timestamp()
        day.check_start(coverage, start+240)
        for offset in [-1, 241, 489]:
            with self.assertRaisesRegex(CollectionError, 'STALE_BASE'):
                day.check_start(coverage, start+offset)

    def test_unverified_base_still_finishes_every_slot_without_passing(self):
        self.assertEqual(self.simulate({}, regressed=1), [])
        self.assertEqual(self.simulate({}, conflicts=1), [])

    def test_full_day_clean(self):
        self.assertEqual(self.simulate({}), [])

    def test_continuous_outage_is_bounded(self):
        self.assertEqual(len(self.simulate(dict.fromkeys(range(1441), 'NETWORK_ERROR'))), day.ROTATIONS)

    def test_resume_and_reset(self):
        errors = dict.fromkeys([8,9,11,12,13,576,577,578], 'NETWORK_ERROR')
        errors[10] = 'PAGE_MISMATCH'
        self.assertEqual(self.simulate(errors), [14,579])

    def test_repeated_connect_timeouts_leave_recovery_window(self):
        # A runner which has already worked still waits for three failures.
        errors = dict.fromkeys(range(6,11), 'NETWORK_ERROR')
        self.assertEqual(self.simulate(errors, exhausted=errors), [9,10,11])
        self.assertEqual(self.simulate(errors), [9])

    def test_first_scheduled_replacement_cannot_connect(self):
        # Run 52694457224: the new runners all timed out on both attempts.
        # Model three unreachable replacements, then a healthy one.
        errors = dict.fromkeys(range(5,8), 'NETWORK_ERROR')
        self.assertEqual(self.simulate(errors, exhausted=errors), [6,7,8])
        self.assertEqual(self.simulate(errors), [8])
        # Neither the initial runner nor a later working runner is a probe.
        initial = dict.fromkeys(range(3), 'NETWORK_ERROR')
        self.assertEqual(self.simulate(initial, exhausted=initial), [3])

    def test_late_replacement_probes_on_first_attempt_without_replaying_missed_slots(self):
        errors = {5: 'SLOT_MISSED', 6: 'SLOT_MISSED', 7: 'NETWORK_ERROR'}
        self.assertEqual(self.simulate(errors, exhausted={7}, missed={5, 6}), [8])
        self.assertEqual(self.simulate(errors, missed={5, 6}), [])
        # Slot 6 did issue requests before failing its timing check.
        self.assertEqual(self.simulate(errors, exhausted={7}, missed={5}), [])

    def test_late_network_handoff_and_initial_runner(self):
        errors = dict.fromkeys((8, 9, 10, 12), 'NETWORK_ERROR')
        errors[11] = 'SLOT_MISSED'
        self.assertEqual(self.simulate(errors, exhausted={12}, missed={11}), [11, 13])
        initial = {0: 'SLOT_MISSED', 1: 'NETWORK_ERROR'}
        self.assertEqual(self.simulate(initial, exhausted={1}, missed={0}), [])

    def test_later_scheduled_replacement_and_exhaustion(self):
        errors = dict.fromkeys(range(288,297), 'NETWORK_ERROR')
        self.assertEqual(self.simulate(errors, exhausted=errors), list(range(289,295)))
        self.assertEqual(self.simulate({288: 'PAGE_MISMATCH'}, exhausted={288}), [])

    def test_success_gap_is_separate_from_attempt_cadence(self):
        samples = [dict(slot=i, ok=i in (4,15), start=i*60, calls=1,
                        rows=1, compared=1, different=0) for i in range(16)]
        report = day.summary(samples, 0)
        self.assertEqual(report['maxGap'], 60)
        self.assertEqual(report['maxSuccessGap'], 660)
        self.assertIsNone(day.summary(samples[:15], 0)['maxSuccessGap'])
        self.assertFalse(report['passed'])

    def test_both_attempts_must_fail_while_connecting(self):
        from server.client import _StatusConnectTimeout
        from urllib.error import URLError
        from unittest.mock import Mock
        for second, expected in [(_StatusConnectTimeout(), True), (TimeoutError(), False)]:
            client = day.ShadowClient('test', budget=day.CallBudget(6,6), retries=1,
                                      status_page_size=9999, network_retry_timeout=10,
                                      sleeper=lambda _: None, opener=Mock(side_effect=[
                                          URLError(_StatusConnectTimeout()), URLError(second)]))
            start = datetime.fromisoformat(day.DATES[0]).replace(hour=day.START_HOUR, tzinfo=day.KST)
            ctx = dict(anchor=start.timestamp(), coverage=day.iso(start-timedelta(minutes=1)))
            with patch.object(day.time, 'time', return_value=ctx['anchor']), patch.object(
                    day, 'utcnow', return_value=start):
                item = day.sample(ctx, 0, client, Path('.'))
            self.assertEqual(item['error'], 'NETWORK_ERROR')
            self.assertEqual(bool(item.get('connectExhausted')), expected)

    def test_reject_corruption(self):
        with self.assertRaises(CollectionError):
            self.simulate({}, corrupt=True)
