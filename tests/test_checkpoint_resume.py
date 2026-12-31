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
                          "github.event.before == '13b8bcecddb1a4361f46af396d763aba7ae50caf'",
                          "startsWith(github.event.head_commit.message, '[ev-probe-05]')",
                          "vars.PAUSE_EV_COLLECTION != 'true'", "vars.EV_STATUS_OWNER == 'actions'"):
            self.assertEqual(self.workflow.count(condition), 15)
        self.assertLess(self.workflow.index('gh api'), self.workflow.index('DATA_GO_KR_SERVICE_KEY'))
        for date, reserve, production in [('2026-12-31', 17292, 12708), ('2027-01-01', 8646, 21354)]:
            self.assertEqual(allowance(date), reserve)
            self.assertEqual(ceiling(30000, date), production)
