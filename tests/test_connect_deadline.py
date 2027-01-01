import unittest
from datetime import datetime
from unittest.mock import Mock

from scripts.next_collection import retry_due, successor


class ConnectDeadlineTests(unittest.TestCase):
    base = '2026-12-31T20:11:03Z'
    epoch = int(datetime.fromisoformat(base).timestamp())

    def dispatch_age(self, failed, setup, exhausted=True):
        return retry_due(self.epoch + setup, failed, True, self.base,
                         connect_exhausted=exhausted) - self.epoch - 25

    def test_three_dead_runners_replay(self):
        # #1114 saved the failure at +453s, finished setup at +466s.
        stamp = '2026-12-31T20:18:36.062653Z'
        self.assertEqual(self.dispatch_age(stamp, 466, False), 515)
        first = self.dispatch_age(stamp, 466)
        self.assertEqual(first, 466)
        # Replay #1115 with the same setup and transport durations, 49s earlier.
        self.assertEqual(self.dispatch_age('2026-12-31T20:19:55.811532Z', 545), 545)
        # The original failure remains too late for a delta.
        self.assertEqual(self.dispatch_age('2026-12-31T20:20:44.811532Z', 594), 654)

    def test_immediate_rotation_only_in_early_window(self):
        for age in range(300, 600):
            stamp = datetime.fromtimestamp(self.epoch + age, datetime.fromisoformat(self.base).tzinfo)
            dispatch = self.dispatch_age(stamp.isoformat(), age)
            if age < 465:
                self.assertEqual(dispatch, age)
            elif age <= 480:
                self.assertEqual(dispatch, 515)
            elif age < 540:
                self.assertEqual(dispatch, 540)
            else:
                self.assertGreaterEqual(dispatch, 600)
        stamp = '2026-12-31T20:19:55Z'
        self.assertEqual(self.dispatch_age(stamp, 545, False), 820)
        self.assertEqual(self.dispatch_age(stamp, 550), 550)
        self.assertEqual(self.dispatch_age(stamp, 551), 826)
        self.assertEqual(self.dispatch_age('2026-12-31T20:15:59Z', 305), 580)

    def test_yield_to_pending_schedule_in_both_windows(self):
        for failure, setup, wait in [('20:18:10', 440, 0), ('20:19:10', 505, 35)]:
            for other in (True, False):
                response = b'{"workflow_runs":[{"id":17,"status":"in_progress"}]}'
                if other:
                    response = b'{"workflow_runs":[{"id":17,"status":"in_progress"},{"id":18,"status":"queued"}]}'
                api = Mock(side_effect=[b'{"state":"active"}', response, b''])
                sleep = Mock()
                result = successor('', 17, now=lambda: self.epoch + setup, sleep=sleep,
                                   api=api, retry=True, prior_failure=True,
                                   failed_at='2026-12-31T'+failure+'Z',
                                   retry_coverage=self.base, connect_exhausted=True)
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [wait] if wait else [])
                self.assertEqual(api.call_count, 2 if other else 3)
                self.assertEqual(result, 'another run pending' if other else 'requested')
                if not other:
                    self.assertIn('inputs[network_retry]=true', api.call_args.args)
                    self.assertIn('inputs[collection_mode]=auto', api.call_args.args)

    def test_first_exhaustion_handoff_and_following_windows(self):
        base = '2026-12-31T22:04:48Z'
        epoch = int(datetime.fromisoformat(base).timestamp())
        def when(age):
            return datetime.fromtimestamp(epoch + age, datetime.fromisoformat(base).tzinfo).isoformat()

        # #1134 lost 23 seconds before dispatch. A saved first failure may
        # yield immediately. Network retries still use the bounded windows.
        for coverage, exhausted, age, expected in (
                (base, True, 337, 349), (base, False, 337, 372),
                (None, True, 337, 372), ('bad', True, 337, 372),
                (base[:-1], True, 337, 372), (base, True, 299, 334),
                (base, True, 540, 575)):
            self.assertEqual(retry_due(epoch+age+12, when(age), False, coverage,
                                       connect_exhausted=exhausted)-epoch-25, expected)
        # Replay #1134 through #1136 with 8 seconds saved per runner.
        for failed, ready, prior, dispatch in [(329,341,False,341), (402,454,True,454),
                                                (523,540,True,540)]:
            self.assertEqual(retry_due(epoch+ready, when(failed), prior, base,
                                       connect_exhausted=True)-epoch-25, dispatch)
        api = Mock(side_effect=[b'{"state":"active"}',
                   b'{"workflow_runs":[{"id":17,"status":"in_progress"},{"id":18,"status":"queued"}]}'])
        sleep = Mock()
        self.assertEqual(successor('', 17, now=lambda: epoch+349, sleep=sleep, api=api,
                                   retry=True, failed_at=when(337), retry_coverage=base,
                                   connect_exhausted=True), 'another run pending')
        sleep.assert_not_called()
        self.assertEqual(api.call_count, 2)

    def test_checkpoint_unchanged_even_after_multiple_rotations(self):
        # #1245-1247: allow 30s per failed standby incl. two TLS timeouts,
        # setup and handoff. Healthy runner gets 180s to publish after start.
        for age in [120, 149, 150, 210, 240, 270, 300, 330]:
            api = Mock(side_effect=[b'{"state":"active"}',
                b'{"workflow_runs":[{"id":17,"status":"in_progress"}]}', b''])
            waits = []
            result = successor(self.base, 17, now=lambda: self.epoch+age,
                               api=api, sleep=waits.append, standby=True)
            self.assertEqual(result, 'requested')
            self.assertEqual(waits, [150-age] if age < 150 else [])
            self.assertIn('inputs[due_epoch]='+str(self.epoch+300), api.call_args.args)
            self.assertIn('inputs[network_retry]=false', api.call_args.args)
            self.assertLess(max(301, age + sum(waits) + 25) + 180, 600)
        self.assertEqual(self.dispatch_age('2026-12-31T20:17:23Z', 392), 392)


    def test_preflight_replays_without_early_provider_calls(self):
        # Start age, measured dispatch sleep, observed collection or runner age.
        # #1288 -> #1291, #1364 -> #1371, #1475 -> #1482 runner after six rotations.
        for age, old_wait, behind in [(171,39,361),(130,80,438),(187,23,425)]:
            api = Mock(side_effect=[b'{"state":"active"}',
                b'{"workflow_runs":[{"id":17,"status":"in_progress"}]}', b''])
            waits = []
            successor(self.base,17,now=lambda:self.epoch+age,api=api,
                      sleep=waits.append,standby=True)
            saved = old_wait - sum(waits)
            self.assertEqual(saved,min(60,old_wait))
            self.assertIn('inputs[due_epoch]='+str(self.epoch+300),api.call_args.args)
            self.assertEqual(api.call_count,3)
            self.assertLess(max(301,behind-saved),behind)

    def test_earlier_probe_does_not_narrow_publication_repair(self):
        api=Mock(side_effect=[b'{"state":"active"}',
            b'{"workflow_runs":[{"id":17,"status":"in_progress"}]}',b''])
        successor(self.base,17,now=lambda:self.epoch+160,api=api,
                  sleep=self.fail,standby=True,repair_publication=True)
        self.assertIn('inputs[collection_mode]=skip',api.call_args.args)
