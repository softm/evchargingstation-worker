import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from scripts.collect import export_status_checkpoint
from scripts.next_collection import successor

class SuccessorTests(unittest.TestCase):
    def exercise(self,age=150,other=None,active=True,retry=False,prior_failure=False,failed_at=None,retry_coverage=None):
        calls=[]
        waiting=[]
        def api(route,*args):
            if args: calls.append(args);return b''
            if '/runs?' not in route: return json.dumps(dict(state='active' if active else 'disabled'))
            runs=[dict(id=42,status='in_progress')]
            if other: runs.append(dict(id=43,status=other))
            return json.dumps({'workflow_runs':runs})
        result=successor('2026-01-01T00:00:00Z',42,lambda:1767225600+age,waiting.append,api,
                         retry=retry,prior_failure=prior_failure,failed_at=failed_at,retry_coverage=retry_coverage)
        return result,calls,waiting
    def test_single_dispatch_anchored_to_coverage(self):
        status,calls,wait=self.exercise()
        self.assertEqual((status,len(calls),wait),('requested',1,[125]))
        self.assertIn('inputs[due_epoch]=1767225900',calls[0])
        self.assertIn('ref=main',calls[0])
    def test_yield_to_native_or_other_pending_run(self):
        for state in ['queued','pending','in_progress','waiting']:
            self.assertFalse(self.exercise(other=state)[1])
    def test_retry_marks_next_run_and_never_invents_a_receipt(self):
        status,calls,wait=self.exercise(retry=True)
        self.assertEqual((status,len(calls),wait),('requested',1,[35]))
        self.assertIn('inputs[network_retry]=true',calls[0])
    def test_no_fast_loop_on_prolonged_outage(self):
        status,calls,wait=self.exercise(retry=True,prior_failure=True)
        self.assertEqual((status,len(calls),wait),('requested',1,[275]))
        self.assertIn('inputs[network_retry]=true',calls[0])
        status,calls,wait=self.exercise(prior_failure=True)
        self.assertEqual(wait,[125])
        self.assertIn('inputs[network_retry]=false',calls[0])
    def test_first_retry_counts_elapsed_setup_after_ledger_failure_record(self):
        stamp='2026-01-01T00:02:14.426477+00:00'
        status,calls,wait=self.exercise(retry=True,failed_at=stamp)
        self.assertEqual((status,len(calls),wait),('requested',1,[19]))
        self.assertIn('inputs[due_epoch]=1767225794',calls[0])
        self.assertIn('inputs[network_retry]=true',calls[0])
        self.assertEqual(self.exercise(retry=True,failed_at=stamp,prior_failure=True)[2],[275])
        self.assertEqual(self.exercise(failed_at=stamp)[2],[125])
    def test_late_retry_still_yields_to_schedule(self):
        stamp='2026-01-01T00:01:00Z'
        self.assertEqual(self.exercise(retry=True,failed_at=stamp,other='queued'),('another run pending',[],[]))
        status,calls,wait=self.exercise(retry=True,failed_at=stamp)
        self.assertEqual((status,len(calls),wait),('requested',1,[]))
    def test_untrusted_failure_clock_keeps_original_backoff(self):
        for stamp in ('','invalid','2026-01-01T00:02:14','2026-01-01T00:03:00Z','2025-12-31T23:00:00Z'):
            self.assertEqual(self.exercise(retry=True,failed_at=stamp)[2],[35])
    def test_second_failure_rejoins_before_delta_expires_only_once(self):
        # 04:49:18 coverage, 04:56:36 failure, 04:56:54 successor setup.
        options=dict(age=456,retry=True,prior_failure=True,failed_at='2026-01-01T00:07:18Z',
                     retry_coverage='2026-01-01T09:00:00+09:00')
        status,calls,wait=self.exercise(**options)
        self.assertEqual((status,len(calls),wait),('requested',1,[59]))
        self.assertIn('inputs[due_epoch]=1767226140',calls[0])
        self.assertIn('inputs[network_retry]=true',calls[0])
        self.assertEqual(self.exercise(**options,other='queued'),('another run pending',[],[59]))
        self.assertFalse(self.exercise(**options,active=False)[1])
        options.update(age=515,failed_at='2026-01-01T00:08:35Z')
        self.assertEqual(self.exercise(**options)[2],[275])
    def test_invalid_or_late_checkpoint_keeps_normal_outage_interval(self):
        for age,stamp in [(456,None),(456,'invalid'),(456,'2026-01-01T00:00:00'),
                          (456,'2026-01-01T00:08:00Z'),(456,'2026-01-01T00:03:00Z'),
                          (481,'2026-01-01T00:00:00Z'),(610,'2026-01-01T00:00:00Z')]:
            self.assertEqual(self.exercise(age=age,retry=True,prior_failure=True,
                failed_at='2026-01-01T00:07:18Z',retry_coverage=stamp)[2],[275])
    def test_only_status_attempts_export_an_aware_checkpoint(self):
        with TemporaryDirectory() as directory:
            root=Path(directory)
            dest=root/'out'
            attempts={'getChargerStatus':3}
            export_status_checkpoint(root,attempts,dest)
            for stamp in ('invalid','2026-01-01T00:00:00','2026-01-01T00:00:00Z\nretry=true'):
                (root/'manifest.json').write_text(json.dumps({'statusCoverageAt':stamp}))
                export_status_checkpoint(root,attempts,dest)
            (root/'manifest.json').write_text(json.dumps({'statusCoverageAt':'2026-01-01T00:00:00Z'}))
            for calls in ({},{'getChargerInfo':54},{**attempts,'getChargerInfo':1}):
                export_status_checkpoint(root,calls,dest)
            self.assertFalse(dest.exists())
            export_status_checkpoint(root,attempts,dest)
            self.assertEqual(dest.read_text(),'retry_coverage=2026-01-01T00:00:00+00:00\n')
    def test_disabled(self):
        self.assertFalse(self.exercise(active=False)[1])
    def test_late_job_does_not_burst_or_drift(self):
        status,calls,wait=self.exercise(age=540)
        self.assertEqual((status,len(calls),wait),('requested',1,[]))
    def test_clock_skew(self):
        with self.assertRaises(ValueError): self.exercise(-30)
