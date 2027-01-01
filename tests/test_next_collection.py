import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from scripts.collect import export_status_checkpoint
from scripts.next_collection import successor

class SuccessorTests(unittest.TestCase):
    def exercise(self,age=150,other=None,active=True,retry=False,prior_failure=False,failed_at=None,retry_coverage=None,recovery_seconds=None,connect_exhausted=False,standby=False):
        calls=[]
        waiting=[]
        def api(route,*args):
            if args: calls.append(args);return b''
            if '/runs?' not in route: return json.dumps(dict(state='active' if active else 'disabled'))
            runs=[dict(id=42,status='in_progress')]
            if other: runs.append(dict(id=43,status=other))
            return json.dumps({'workflow_runs':runs})
        result=successor('2026-01-01T00:00:00Z',42,lambda:1767225600+age,waiting.append,api,
                         retry=retry,prior_failure=prior_failure,failed_at=failed_at,retry_coverage=retry_coverage,
                         recovery_seconds=recovery_seconds, connect_exhausted=connect_exhausted,standby=standby)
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
                          (516,'2026-01-01T00:00:00Z'),(610,'2026-01-01T00:00:00Z')]:
            self.assertEqual(self.exercise(age=age,retry=True,prior_failure=True,
                failed_at='2026-01-01T00:07:18Z',retry_coverage=stamp)[2],[275])

    def test_setup_after_second_failure_does_not_consume_retry_eligibility(self):
        # Run 224: coverage 06:13:15, network failure 06:21:00, setup 06:21:33.
        opts=dict(retry=True,prior_failure=True,retry_coverage='2026-01-01T00:00:00Z',
                  failed_at='2026-01-01T00:07:45.063185Z')
        status,calls,wait=self.exercise(age=498,**opts)
        self.assertEqual((status,len(calls),wait),('requested',1,[17]))
        self.assertIn('inputs[due_epoch]=1767226140', calls[0])
        self.assertEqual(self.exercise(age=498,other='queued',**opts),('another run pending',[],[17]))
        self.assertFalse(self.exercise(age=498,active=False,**opts)[1])

    def test_failure_and_dispatch_deadlines_are_independent(self):
        opts=dict(retry=True,prior_failure=True,retry_coverage='2026-01-01T00:00:00Z',
                  failed_at='2026-01-01T00:08:00Z')
        self.assertEqual(self.exercise(age=481,**opts)[2],[34])
        self.assertEqual(self.exercise(age=515,**opts)[2],[])
        self.assertEqual(self.exercise(age=516,**opts)[2],[275])
        for stamp in ('2026-01-01T00:08:00.000001Z','2026-01-01T00:08:01Z',
                      '2026-01-01T00:04:59.999999Z'):
            opts.update(failed_at=stamp)
            self.assertEqual(self.exercise(age=498,**opts)[2],[275])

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
    def test_inventory_drift_yields_to_schedule_and_cannot_loop(self):
        from scripts.next_collection import retry_outputs
        failure = dict(status="error", code="INCONSISTENT_PAGES",
                       attemptedAt="2026-01-01T00:02:14Z")
        incomplete = dict(failure, code="INCOMPLETE_PAGE")
        self.assertEqual(retry_outputs(incomplete, False), {"retry": "true"})
        self.assertEqual(retry_outputs(incomplete, True), {})
        outputs = retry_outputs(failure, prior_failure=False)
        self.assertEqual(outputs, {"retry": "true"})
        options = dict(retry=outputs["retry"] == "true", failed_at=outputs.get("failed_at"),
                       standby=True)
        status, calls, wait = self.exercise(**options)
        self.assertEqual((status, len(calls), wait), ("requested", 1, []))
        self.assertIn("inputs[network_retry]=true", calls[0])
        self.assertIn("inputs[collection_mode]=auto", calls[0])
        self.assertEqual(self.exercise(other="queued", **options)[1], [])
        self.assertEqual(retry_outputs(failure, prior_failure=True), {})
        for code in ("INVALID_LEDGER", "DAILY_BUDGET_EXCEEDED", "RUN_BUDGET_EXCEEDED",
                     "STATUS_CONFLICT", "DUPLICATE_INVENTORY", "COLLECTION_FAILED"):
            self.assertEqual(retry_outputs(dict(failure, code=code), False), {})
        self.assertEqual(retry_outputs(dict(failure, status="success"), False), {})

    def test_production_dispatches_first_failure_now_but_bounds_retries(self):
        from scripts.next_collection import retry_outputs
        for code in ('PAGE_MISMATCH', 'TEMPORARY_PROVIDER_ERROR', 'NETWORK_ERROR'):
            error = dict(status='error', code=code)
            self.assertEqual(retry_outputs(error,False), {'retry':'true'})
            result,calls,wait=self.exercise(standby=True,retry=True)
            self.assertEqual((result,len(calls),wait),('requested',1,[]))
            self.assertIn('inputs[network_retry]=true',calls[0])
            self.assertIn('inputs[collection_mode]=auto',calls[0])
            if code!='NETWORK_ERROR':
                self.assertFalse(retry_outputs(error,True))
        self.assertEqual(self.exercise(standby=True,retry=True,prior_failure=True)[2],[275])
        self.assertFalse(self.exercise(standby=True,retry=True,other='queued')[1])

    def test_temporary_server_errors_do_not_include_throttle_auth_or_quota(self):
        from scripts.collect import attempt_code
        from server.client import CollectionError
        for status in (400,401,403,429,500,502,503,504):
            error=CollectionError('HTTP_ERROR','test',retryable=True)
            error.http_status=status
            self.assertEqual(attempt_code(error),'TEMPORARY_PROVIDER_ERROR' if status>=500 else 'HTTP_ERROR')
        for code in ('01','04','05','20','22','23','30'):
            self.assertEqual(attempt_code(CollectionError(code,'test',retryable=True)),
                             'TEMPORARY_PROVIDER_ERROR' if code in ('01','04','05') else code)

    def test_network_recovery_retains_failure_clock(self):
        from scripts.next_collection import retry_outputs
        failure = dict(status="error", code="NETWORK_ERROR")
        for prior in (False, True):
            for bad in (None, "invalid", "2026-01-01T00:02:14"):
                self.assertEqual(retry_outputs(dict(failure, attemptedAt=bad), prior), {"retry": "true"})
            stamp = "2026-01-01T00:02:14+00:00"
            self.assertEqual(retry_outputs(dict(failure, attemptedAt=stamp), prior),
                             {"retry": "true", "failed_at": stamp})

    def test_disabled(self):
        self.assertFalse(self.exercise(active=False)[1])
    def test_late_job_does_not_burst_or_drift(self):
        status,calls,wait=self.exercise(age=540)
        self.assertEqual((status,len(calls),wait),('requested',1,[]))
    def test_clock_skew(self):
        with self.assertRaises(ValueError): self.exercise(-30)

    def test_long_mixed_recovery_credits_elapsed_time_once(self):
        # #921: status at 14:08:34, failure 14:11:58, successor setup 14:12:16.
        opts = dict(age=736, retry=True, prior_failure=True,
                    failed_at='2026-01-01T00:11:58Z', recovery_seconds='204')
        status, calls, wait = self.exercise(**opts)
        self.assertEqual((status, len(calls), wait), ('requested', 1, [96]))
        self.assertIn('inputs[network_retry]=true', calls[0])
        self.assertIn('inputs[collection_mode]=auto', calls[0])
        self.assertNotIn('inputs[minute_five]=true', calls[0])
        self.assertEqual(self.exercise(other='queued', **opts), ('another run pending', [], [96]))
        self.assertFalse(self.exercise(active=False, **opts)[1])
        # The next full-only failure must not inherit the previous credit.
        self.assertEqual(self.exercise(**dict(opts, recovery_seconds=''))[2], [275])
        self.assertEqual(self.exercise(**dict(opts, recovery_seconds='344'))[2], [60])

    def test_recovery_credit_requires_valid_retry_context(self):
        opts = dict(age=150, retry=True, prior_failure=True, failed_at='2026-01-01T00:02:14Z')
        for bad in ('', None, '-2', '180.5', '120\n', '005', 'garbage', '1'*10000, '10'):
            self.assertEqual(self.exercise(**opts, recovery_seconds=bad)[2], [275])
        opts.update(recovery_seconds='240')
        for stamp in (None, 'bad', '2026-01-01T00:03:00Z', '2026-01-01T00:02:14'):
            self.assertEqual(self.exercise(**dict(opts, failed_at=stamp))[2], [275])
        self.assertEqual(self.exercise(**dict(opts, prior_failure=False))[2], [19])
        self.assertEqual(self.exercise(**dict(opts, retry=False))[2], [125])

    def test_only_status_then_inventory_exports_elapsed_time(self):
        from scripts.collect import export_recovery_seconds
        with TemporaryDirectory() as directory:
            dest = Path(directory) / 'out'
            for attempts in ({}, {'getChargerInfo':39}, {'getChargerStatus':4},
                             {'getChargerInfo':39, 'getChargerStatus':4}):
                export_recovery_seconds(attempts, 204.99, dest)
            self.assertFalse(dest.exists())
            export_recovery_seconds({'getChargerStatus':4, 'getChargerInfo':39}, 204.99, dest)
            self.assertEqual(dest.read_text(), 'recovery_seconds=204\n')

    def test_final_status_window_hands_off_to_full_recovery_once(self):
        # #934 failed 575.85 seconds after coverage. Setup finished at +591.
        options = dict(age=591, retry=True, prior_failure=True,
                       retry_coverage='2026-01-01T00:00:00Z',
                       failed_at='2026-01-01T00:09:35.851685Z')
        status, calls, wait = self.exercise(**options)
        self.assertEqual((status, len(calls), wait), ('requested', 1, [60]))
        self.assertIn('inputs[due_epoch]=1767226276', calls[0])
        self.assertIn('inputs[collection_mode]=auto', calls[0])
        self.assertIn('inputs[network_retry]=true', calls[0])
        self.assertEqual(self.exercise(other='pending', **options), ('another run pending', [], [60]))
        self.assertFalse(self.exercise(active=False, **options)[1])
        for stamp, age, delay in [('00:08:59.999999', 550, 275), ('00:09:00', 540, 60),
                                  ('00:09:59', 599, 60), ('00:10:00', 601, 275),
                                  ('00:09:45', 601, 275)]:
            with self.subTest(stamp=stamp):
                self.assertEqual(self.exercise(**dict(options, age=age,
                    failed_at='2026-01-01T'+stamp+'Z'))[2], [delay])
        # A full-only failure cannot inherit this credit.
        self.assertEqual(self.exercise(**dict(options, retry_coverage=''))[2], [275])

    def test_last_delta_connect_outage_crosses_expiry_during_setup(self):
        # #1004: 20:26:36 KST checkpoint, 20:36:24.56 failure, 20:36:51 setup.
        opts = dict(age=615, retry=True, prior_failure=True, connect_exhausted=True,
                    retry_coverage='2026-01-01T09:00:00+09:00',
                    failed_at='2026-01-01T00:09:48.564207Z')
        status, calls, waits = self.exercise(**opts)
        self.assertEqual((status, len(calls), waits), ('requested', 1, [60]))
        self.assertIn('inputs[due_epoch]=1767226300', calls[0])
        self.assertIn('inputs[collection_mode]=auto', calls[0])
        self.assertIn('inputs[network_retry]=true', calls[0])
        self.assertEqual(self.exercise(other='pending', **opts), ('another run pending', [], [60]))
        self.assertFalse(self.exercise(active=False, **opts)[1])
        for change in (dict(connect_exhausted=False), dict(retry_coverage=''),
                       dict(failed_at='2026-01-01T00:10:00Z'),
                       dict(failed_at='2026-01-01T00:08:59Z'), dict(age=649)):
            with self.subTest(change=change):
                self.assertEqual(self.exercise(**dict(opts, **change))[2], [275])
        self.assertEqual(self.exercise(**dict(opts, age=600))[2], [60])

    def test_only_three_first_page_connect_timeouts_mark_the_handoff(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'manifest.json').write_text(json.dumps({'statusCoverageAt':'2026-01-01T00:00:00Z'}))
            dest = root/'out'
            for calls, timeouts, expected in [
                    ({'getChargerStatus':3}, [1,2,3], True),
                    ({'getChargerStatus':3}, [1,2], False),
                    ({'getChargerStatus':4}, [1,2,3], False),
                    ({'getChargerStatus':3, 'getChargerInfo':1}, [1,2,3], False),
                    ({'getChargerInfo':3}, [1,2,3], False)]:
                dest.write_text('')
                export_status_checkpoint(root, calls, dest, timeouts)
                self.assertEqual('connect_exhausted=true' in dest.read_text().splitlines(), expected)

class DispatchRecoveryTests(unittest.TestCase):
    def simulate(self, other=None, disabled=False, moved=False, second_error=False, unknown=False):
        import subprocess
        from unittest.mock import patch
        from scripts.next_collection import gh, WORKFLOW
        self.posts, self.waits = [], []
        self.reads = 0
        def response(command, **kwargs):
            route = command[2]
            if route == WORKFLOW+'/dispatches':
                self.posts.append(command)
                if unknown:
                    raise subprocess.TimeoutExpired(command, 25)
                if len(self.posts) == 1 or second_error:
                    raise subprocess.CalledProcessError(1, command,
                        stderr=b'gh: Failed to run workflow dispatch (HTTP 500)\n')
                return b''
            if route.endswith('/commits/main'):
                return json.dumps(dict(sha='new' if moved else 'original'))
            if route == WORKFLOW:
                return json.dumps(dict(state='disabled_manually' if disabled and self.posts else 'active'))
            self.assertEqual(route, WORKFLOW+'/runs?branch=main&per_page=12')
            self.reads += 1
            runs = [dict(id=42, run_number=980, status='in_progress', head_sha='original'),
                    dict(id=41, run_number=979, status='completed')]
            if other and self.reads == 3:
                runs.insert(0, dict(id=43, run_number=981, status=other))
            return json.dumps(dict(workflow_runs=runs))
        with patch('scripts.next_collection.subprocess.check_output', side_effect=response):
            return successor('2026-12-31T09:40:47Z', 42, now=lambda:1798710220,
                             sleep=self.waits.append, api=gh)

    def test_980_rejected_dispatch_rechecks_and_preserves_checkpoint(self):
        self.assertEqual(self.simulate(), 'requested after HTTP 500')
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0], self.posts[1])
        self.assertIn('inputs[due_epoch]=1798710347', self.posts[1])
        self.assertEqual(self.waits, [102, 10, 15])
        self.assertEqual(self.reads, 3)

    def test_delayed_successor_schedule_or_new_revision_blocks_second_post(self):
        for state in ('waiting', 'queued', 'pending', 'in_progress', 'completed'):
            self.assertEqual(self.simulate(other=state), 'another run observed')
            self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.simulate(disabled=True), 'disabled')
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.simulate(moved=True), 'superseded')
        self.assertEqual(len(self.posts), 1)

    def test_no_loop_or_retry_after_uncertain_delivery(self):
        import subprocess
        from scripts.next_collection import DispatchRejected, gh, WORKFLOW
        from unittest.mock import patch
        with self.assertRaises(DispatchRejected):
            self.simulate(second_error=True)
        self.assertEqual(len(self.posts), 2)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.simulate(unknown=True)
        self.assertEqual(len(self.posts), 1)
        for message in (b'gh: HTTP 500', b'gh: timeout', b'gh: Forbidden (HTTP 403)'):
            with patch('scripts.next_collection.subprocess.check_output',
                       side_effect=subprocess.CalledProcessError(1, 'gh', stderr=message)):
                with self.assertRaises(subprocess.CalledProcessError):
                    gh(WORKFLOW+'/dispatches', '--method', 'POST')
