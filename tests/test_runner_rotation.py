import io
from datetime import datetime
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
    def simulate(self, failures, corrupt=False, exhausted=()):
        seen = []
        def observe(ctx, slot, *_):
            seen.append(slot)
            error = failures.get(slot)
            result = dict(slot=slot, start=ctx['anchor']+slot*60, calls=2 if error else 1,
                          ok=not error, rows=1, compared=1, different=0, kst=day.DATES[0])
            if error:
                result['error'] = error
                result['connectExhausted'] = slot in exhausted
            return result

        with TemporaryDirectory() as tmp, patch.dict(os.environ, dict(
                GITHUB_RUN_ATTEMPT='1', GITHUB_SHA='abc', GITHUB_RUN_ID='123',
                GITHUB_OUTPUT='output', DAY_LIMIT='30000', DATA_GO_KR_SERVICE_KEY='test')), \
                patch.object(day, 'initial', return_value=dict(
                    coverage='2026-12-31T06:30:00Z', samples=[], rows={}, run='123', sha='abc', generation='base')), \
                patch.object(day.time, 'time', return_value=1798698600), patch.object(day, 'sample', observe), redirect_stdout(io.StringIO()):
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
                self.assertEqual(rc, int(bool(failures)))
                self.assertEqual(data['summary']['passed'], not failures)
                self.assertEqual(data['summary']['invalid'], sorted(failures))
                return [h['next'] for h in data['handoffs'] if h['cause']=='network']
            finally:
                os.chdir(old)

    def test_stale_baseline(self):
        coverage = '2026-12-31T06:30:00Z'
        start = datetime.fromisoformat(coverage.replace('Z', '+00:00')).timestamp()
        day.check_start(coverage, start+240)
        for offset in [-1, 241, 489]:
            with self.assertRaisesRegex(CollectionError, 'STALE_BASE'):
                day.check_start(coverage, start+offset)

    def test_full_day_clean(self):
        self.assertEqual(self.simulate({}), [])

    def test_continuous_outage_is_bounded(self):
        self.assertEqual(len(self.simulate(dict.fromkeys(range(1441), 'NETWORK_ERROR'))), day.ROTATIONS)

    def test_resume_and_reset(self):
        errors = dict.fromkeys([8,9,11,12,13,576,577,578], 'NETWORK_ERROR')
        errors[10] = 'PAGE_MISMATCH'
        self.assertEqual(self.simulate(errors), [14,579])

    def test_repeated_connect_timeouts_leave_recovery_window(self):
        errors = dict.fromkeys(range(5,10), 'NETWORK_ERROR')
        self.assertEqual(self.simulate(errors, exhausted=errors), [8,9,10])
        self.assertEqual(self.simulate(errors), [8])

    def test_both_attempts_must_fail_while_connecting(self):
        from server.client import _StatusConnectTimeout
        from urllib.error import URLError
        from unittest.mock import Mock
        for second, expected in [(_StatusConnectTimeout(), True), (TimeoutError(), False)]:
            client = day.ShadowClient('test', budget=day.CallBudget(6,6), retries=1,
                                      status_page_size=9999, network_retry_timeout=10,
                                      sleeper=lambda _: None, opener=Mock(side_effect=[
                                          URLError(_StatusConnectTimeout()), URLError(second)]))
            ctx = dict(anchor=1798698600, coverage='2026-12-31T06:29:00Z')
            with patch.object(day.time, 'time', return_value=ctx['anchor']), patch.object(
                    day, 'utcnow', return_value=datetime.fromisoformat('2026-12-31T06:30:00+00:00')):
                item = day.sample(ctx, 0, client, Path('.'))
            self.assertEqual(item['error'], 'NETWORK_ERROR')
            self.assertEqual(bool(item.get('connectExhausted')), expected)

    def test_reject_corruption(self):
        with self.assertRaises(CollectionError):
            self.simulate({}, corrupt=True)
