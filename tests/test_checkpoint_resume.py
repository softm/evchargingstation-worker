"""Offline regression for the cancelled trial on run 52919282321."""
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
        predecessor = dict(id=52919282321, run_number=6, run_attempt=1, head_branch='main',
                           path='.github/workflows/minute-day.yml',
                           head_sha='1ec4e048213f8701a15d88843f36762924adb914',
                           status='completed', conclusion='cancelled')

        def accepts(**changes):
            return subprocess.run(['jq', '-e', expr], text=True, capture_output=True,
                                  input=json.dumps(predecessor | changes)).returncode == 0

        self.assertTrue(accepts())
        for field, value in dict(id=1, head_branch='other', head_sha='another',
                                 run_number=5, run_attempt=2, path='other',
                                 status='in_progress', conclusion='failure').items():
            with self.subTest(field=field):
                self.assertFalse(accepts(**{field: value}))

    def test_one_push_and_unchanged_ledger(self):
        self.assertNotIn('workflow_run:', self.workflow)
        self.assertNotIn('workflow_dispatch:', self.workflow)
        self.assertIn('branches: [main]', self.workflow)
        self.assertIn('needs: [p0, p1, p2]', self.workflow)
        self.assertIn("contains(needs.*.result, 'success')", self.workflow)
        for condition in ("github.event.before == ", "github.run_attempt == '1'",
                          "github.event.before == '3491c058719adc5950a3ac85a57e40d626400294'",
                          "startsWith(github.event.head_commit.message, '[ev-probe-09]')",
                          "vars.PAUSE_EV_COLLECTION != 'true'", "vars.EV_STATUS_OWNER == 'actions'"):
            self.assertEqual(self.workflow.count(condition), 15)
        self.assertLess(self.workflow.index('gh api'), self.workflow.index('DATA_GO_KR_SERVICE_KEY'))
        for date, reserve, production in [('2026-12-31', 17292, 12708), ('2027-01-01', 8310, 21690), ('2027-01-02', 5451, 24549), ('2027-01-03', 4692, 25308)]:
            self.assertEqual(allowance(date), reserve)
            self.assertEqual(ceiling(30000, date), production)

    def test_prior_probe_and_current_run_fit_existing_reservation(self):
        from scripts.minute_day import PRIOR_PROBE_CALLS, PROBE_SLOTS, SLOT_LIMIT, LAST, START_HOUR
        self.assertEqual(PRIOR_PROBE_CALLS, 21)
        total = PRIOR_PROBE_CALLS + (PROBE_SLOTS + LAST - 60 * START_HOUR) * SLOT_LIMIT
        self.assertEqual(total, 5451)
        self.assertLessEqual(total, allowance('2027-01-02'))

    def test_kst_launch_window_and_cross_midnight_reservations(self):
        from datetime import datetime
        from scripts.minute_day import in_start_window, LAST, PROBE_SLOTS, SLOT_LIMIT
        from server.client import KST
        for stamp, valid in [('02 08:59:59', False), ('02 09:00:00', True),
                             ('02 12:59:59', True), ('02 13:00:00', False),
                             ('03 09:00:00', False)]:
            anchor = datetime.fromisoformat('2027-01-' + stamp + '+09:00')
            self.assertEqual(in_start_window(anchor), valid)
            if valid:
                calls = {'2027-01-02': 21 + PROBE_SLOTS * SLOT_LIMIT, '2027-01-03': 0}
                for slot in range(LAST+1):
                    for offset in (0, 59):
                        day = datetime.fromtimestamp(anchor.timestamp()+60*slot+offset, KST)
                        calls[day.date().isoformat()] += SLOT_LIMIT // 2
                for date, used in calls.items():
                    self.assertLessEqual(used, allowance(date))
