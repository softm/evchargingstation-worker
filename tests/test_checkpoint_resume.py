"""Offline regression for the completed failed probe on run 53225739126."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import unittest

from scripts.minute_day import ceiling, allowance


class CheckpointResumeTest(unittest.TestCase):
    workflow = Path('.github/workflows/minute-day.yml').read_text()

    @unittest.skipUnless(shutil.which('jq'), 'requires the Actions runner jq executable')
    def test_predecessor_filter(self):
        expr = re.search(r"jq -e '([^']+)'", self.workflow)[1]
        predecessor = dict(id=53225739126, run_number=15, run_attempt=1, head_branch='main',
                           path='.github/workflows/minute-day.yml',
                           head_sha='1d353a37e95088353813f58936625a4b6d7c2cfc',
                           status='completed', conclusion='failure')

        def accepts(**changes):
            return subprocess.run(['jq', '-e', expr], text=True, capture_output=True,
                                  input=json.dumps(predecessor | changes)).returncode == 0

        self.assertTrue(accepts())
        for field, value in dict(id=1, head_branch='other', head_sha='another',
                                 run_number=5, run_attempt=2, path='other',
                                 status='in_progress', conclusion='success').items():
            with self.subTest(field=field):
                self.assertFalse(accepts(**{field: value}))

    def test_one_push_and_unchanged_ledger(self):
        self.assertNotIn('workflow_run:', self.workflow)
        self.assertNotIn('workflow_dispatch:', self.workflow)
        self.assertIn('branches: [main]', self.workflow)
        self.assertIn('needs: [p0, p1, p2]', self.workflow)
        self.assertIn("contains(needs.*.result, 'success')", self.workflow)
        for condition in ("github.event.before == ", "github.run_attempt == '1'",
                          "github.event.before == '93bfef1bcf6d08d4793825e3e0e53403e25eff17'",
                          "startsWith(github.event.head_commit.message, '[ev-probe-10]')",
                          "vars.PAUSE_EV_COLLECTION != 'true'", "vars.EV_STATUS_OWNER == 'actions'"):
            self.assertEqual(self.workflow.count(condition), 15)
        self.assertLess(self.workflow.index('gh api'), self.workflow.index('DATA_GO_KR_SERVICE_KEY'))
        for date, reserve, production in [('2026-12-31', 17292, 12708), ('2027-01-01', 8310, 21690), ('2027-01-02', 5451, 24549), ('2027-01-03', 8292, 21708)]:
            self.assertEqual(allowance(date), reserve)
            self.assertEqual(ceiling(30000, date), production)

    def test_prior_probe_and_current_run_fit_existing_reservation(self):
        from scripts.minute_day import PRIOR_PROBE_CALLS, PROBE_SLOTS, SLOT_LIMIT, LAST, START_HOUR
        self.assertEqual(PRIOR_PROBE_CALLS, 38)
        total = PRIOR_PROBE_CALLS + (PROBE_SLOTS + LAST - 60 * START_HOUR) * SLOT_LIMIT
        self.assertEqual(total, 1508)
        self.assertLessEqual(total, allowance('2027-01-02'))

    def test_kst_launch_window_and_cross_midnight_reservations(self):
        from datetime import datetime
        from scripts.minute_day import in_start_window, LAST, PROBE_SLOTS, SLOT_LIMIT
        from server.client import KST
        for stamp, valid in [('02 19:59:59', False), ('02 20:00:00', True),
                             ('02 22:59:59', True), ('02 23:00:00', False),
                             ('03 20:00:00', False)]:
            anchor = datetime.fromisoformat('2027-01-' + stamp + '+09:00')
            self.assertEqual(in_start_window(anchor), valid)
            if valid:
                calls = {'2027-01-02': 38 + PROBE_SLOTS * SLOT_LIMIT, '2027-01-03': 0}
                for slot in range(LAST+1):
                    for offset in (0, 59):
                        day = datetime.fromtimestamp(anchor.timestamp()+60*slot+offset, KST)
                        calls[day.date().isoformat()] += SLOT_LIMIT // 2
                for date, used in calls.items():
                    self.assertLessEqual(used, allowance(date))

    def test_bounded_baseline_wait_without_provider_calls(self):
        # #1623 lost the first station lookup. Give the serialized collector
        # room for three later observations before starting the trial.
        workflow = self.workflow
        self.assertEqual(workflow.count('time.sleep(150)'), 1)
        self.assertEqual(workflow.count('run: *freshness'), 6)
        for index in range(7):
            self.assertIn(f'key: ev-refresh-{index}-', workflow)
            self.assertIn(f"if: steps.age{index}.outputs.refresh == 'true'", workflow)
        self.assertLess(workflow.index('key: ev-refresh-6-'), workflow.index('DATA_GO_KR_SERVICE_KEY'))
        self.assertIn('check_baseline(base, manifest', workflow)
