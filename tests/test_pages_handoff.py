"""Regression for 52980230641: upload failed after a verified local build."""
from pathlib import Path
import json
import unittest

from scripts.next_collection import successor


class PagesHandoff(unittest.TestCase):
    def test_only_final_upload_failure_can_continue_from_saved_coverage(self):
        workflow = Path('.github/workflows/collect-and-deploy.yml').read_text()
        build, rest = workflow.split('\n  cadence:\n')
        self.assertLess(build.index('id: saved'), build.index('id: clock'))
        self.assertLess(build.index('node scripts/compare-batch.mjs'), build.index('id: clock'))
        self.assertLess(build.index('id: clock'), build.index('id: pages_upload'))
        self.assertIn('if: success() && vars.EV_COLLECTION_HANDOFF', build)
        self.assertIn('pages_upload: ${{ steps.pages_upload.outcome }}', build)
        self.assertIn('ledger_saved: ${{ steps.saved.outcome }}', build)
        guard = rest.split('\n  next-collection:\n')[1].split('runs-on:')[0]
        self.assertIn("""(needs.build.result == 'failure' && needs.deploy.result == 'skipped' &&
         needs.build.outputs.pages_upload == 'failure' && needs.build.outputs.mode == 'auto' &&
         needs.build.outputs.ledger_saved == 'success' && needs.build.outputs.receipt == 'success' &&
         needs.build.outputs.coverage != '')""", guard)
        for condition in ("!cancelled()", "github.run_attempt == '1'", "vars.PAUSE_EV_COLLECTION != 'true'",
                          "vars.EV_COLLECTION_HANDOFF != ''", "vars.EV_STATUS_OWNER == 'actions'"):
            self.assertIn(condition, guard)
        self.assertEqual(workflow.count('row.published=true'), 1)
        self.assertLess(rest.index('node scripts/verify-pages.mjs'), rest.index('row.published=true'))

    def test_upload_failure_uses_regular_slot_and_yields_to_schedule(self):
        for age, pending, waits in [(140, False, [135]), (745, False, []), (745, True, [])]:
            calls, delays = [], []
            def api(route, *args):
                if args:
                    calls.append(args)
                    return b''
                if '/runs?' not in route:
                    return json.dumps(dict(state='active'))
                jobs = [dict(id=52980230641, status='in_progress')]
                if pending:
                    jobs.append(dict(id=52980230642, status='queued', event='schedule'))
                return json.dumps(dict(workflow_runs=jobs))

            successor('2026-12-31T14:18:08Z', 52980230641, lambda: 1798726688 + age,
                      delays.append, api)
            self.assertEqual(delays, waits)
            self.assertEqual(len(calls), 0 if pending else 1)
            if calls:
                self.assertIn('inputs[due_epoch]=1798726988', calls[0])
                self.assertIn('inputs[network_retry]=false', calls[0])
                self.assertNotIn('inputs[minute_five]=true', calls[0])
