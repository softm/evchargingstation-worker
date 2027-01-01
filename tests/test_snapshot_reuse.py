import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

spec = importlib.util.spec_from_file_location('snapshot_reuse', Path(__file__).resolve().parents[1] / 'scripts/can-reuse-snapshot.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class SnapshotReuseTest(unittest.TestCase):
    def test_active_push_yields_only_near_valid_checkpoint(self):
        from datetime import timedelta
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'manifest.json'
            shard = Path(d) / '11.json'
            shard.write_text('{}')
            now = datetime(2026, 12, 29, tzinfo=timezone.utc)
            self.assertEqual(module.push_mode(path, now), 'auto')
            for age, expected in [(-1,'auto'), (0,'skip'), (209,'skip'), (210,'idle'),
                                  (295,'idle'), (300,'idle'), (301,'auto'), (601,'auto')]:
                path.write_text(json.dumps(dict(generatedAt=now.isoformat(),totalStations=1,
                    statusCoverageAt=(now-timedelta(seconds=age)).isoformat(),regions=[dict(path='11.json')])))
                self.assertEqual(module.push_mode(path, now), expected)
                if age == 295:
                    shard.unlink()
                    self.assertEqual(module.push_mode(path, now), 'auto')
                    shard.write_text('{}')

    def test_push_reuses_only_recent_existing_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'manifest.json'
            shard = root / '11.json'
            shard.write_text('{}')
            manifest = {'generatedAt': '2026-10-21T00:00:00Z', 'totalStations': 1,
                        'statusCoverageAt': '2026-10-20T23:59:00Z', 'regions': [{'path': '11.json'}]}
            now = datetime(2026, 10, 21, tzinfo=timezone.utc)
            path.write_text(json.dumps(manifest))
            self.assertTrue(module.can_reuse(path, now))
            for stamp in ['2026-10-20T22:00:00Z', '2026-10-21T01:00:00Z', None]:
                manifest['statusCoverageAt'] = stamp
                path.write_text(json.dumps(manifest))
                self.assertFalse(module.can_reuse(path, now))
            manifest['statusCoverageAt'] = '2026-10-20T23:59:00Z'
            path.write_text(json.dumps(manifest))
            shard.unlink()
            self.assertFalse(module.can_reuse(path, now))

    def test_bot_waits_only_at_boundary_and_rechecks_checkpoint(self):
        from datetime import timedelta
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'manifest.json'
            (Path(d)/'11.json').write_text('{}')
            now=datetime.now(timezone.utc).replace(microsecond=0)
            def update(age):
                path.write_text(json.dumps(dict(generatedAt=now.isoformat(),totalStations=1,
                    statusCoverageAt=(now-timedelta(seconds=age)).isoformat(),regions=[dict(path='11.json')])))
            for age,delay in [(60,0),(209,0),(210,91),(293,8),(300,1),(301,0)]:
                update(age)
                seen=[]
                def advance(seconds):
                    seen.append(seconds)
                    update(age+seconds)
                self.assertEqual(module.can_reuse(path,now,wait_near_expiry=True,sleep=advance),age<210)
                self.assertEqual(seen,[delay] if delay else [])
            update(293)
            self.assertTrue(module.can_reuse(path,now,wait_near_expiry=True,sleep=lambda _:update(1)))
            update(293)
            self.assertTrue(module.can_reuse(path,now,sleep=lambda _:self.fail('push should not wait')))


class StandbyTests(unittest.TestCase):
    def test_tls_only_and_two_confirmed_timeouts(self):
        from unittest.mock import Mock, call
        for errors, expected, n in [
                ([None], True, 1), ([TimeoutError(), None], True, 2),
                ([TimeoutError(), TimeoutError()], False, 2), ([OSError()], True, 1)]:
            factory = Mock()
            conn = factory.return_value
            conn.connect.side_effect = errors
            self.assertEqual(module.transport_ready(factory), expected)
            self.assertEqual(factory.call_args_list, [call('apis.data.go.kr', timeout=3)] * n)
            self.assertEqual(conn.close.call_count, n)
            conn.request.assert_not_called()

    def test_automatic_only_bounded_rotation(self):
        from datetime import timedelta
        from unittest.mock import Mock
        env = dict(GITHUB_REPOSITORY='softm/evchargingstation-worker', GITHUB_REF='refs/heads/main',
                   GITHUB_RUN_ATTEMPT='1', MODE='auto', OWNER='actions', HANDOFF='complete',
                   KEY_READY='true', EVENT='workflow_dispatch', GITHUB_ACTOR='github-actions[bot]')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'manifest.json'
            shard = path.parent / '11.json'
            shard.write_text('{}')
            base = datetime(2027, 1, 1, tzinfo=timezone.utc)
            path.write_text(json.dumps(dict(mode='snapshot', generatedAt=base.isoformat(),
                statusCoverageAt=base.isoformat(),totalStations=1,regions=[dict(path='11.json')])))
            initial = path.read_bytes()
            def check(age, expected, ready=False, **patch):
                probe = Mock(return_value=ready)
                now = base + timedelta(seconds=age)
                self.assertEqual(module.yield_runner(path, dict(env, **patch), now, probe), expected)
                self.assertEqual(probe.call_count, int(expected or ready))
                self.assertEqual(path.read_bytes(), initial)
            for age in (149, 420, 600, 601):
                check(age, False)
            for age in (150, 175, 209, 210, 280, 301, 419):
                check(age, True)
                check(age, False, ready=True)
            check(250, True, EVENT='schedule', GITHUB_ACTOR='owner')
            for k,v in [('EVENT','push'),('GITHUB_ACTOR','manual'),('MODE','full'),
                        ('KEY_READY','false'),('OWNER','cron'),('HANDOFF',''),
                        ('GITHUB_REF','refs/heads/dev'),('GITHUB_RUN_ATTEMPT','2')]:
                check(250, False, **{k:v})
            shard.unlink()
            check(250, False)


    def test_healthy_early_runner_must_wait_and_recheck(self):
        from datetime import timedelta
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'manifest.json'
            (path.parent/'11.json').write_text('{}')
            now=datetime.now(timezone.utc).replace(microsecond=0)
            def write(age):
                path.write_text(json.dumps(dict(mode='snapshot',generatedAt=now.isoformat(),
                    statusCoverageAt=(now-timedelta(seconds=age)).isoformat(),
                    totalStations=1,regions=[dict(path='11.json')])))
            for age in (149,150,187,209,210,299,300,301):
                calls=[]
                write(age)
                def advance(seconds):
                    calls.append(seconds)
                    write(age+seconds)
                result=module.can_reuse(path,now,wait_near_expiry=True,sleep=advance,automatic=True)
                self.assertEqual(calls,[301-age] if 150<=age<=300 else [])
                self.assertEqual(result,age<150)
            write(160)
            self.assertTrue(module.can_reuse(path,now,wait_near_expiry=True,automatic=True,
                                             sleep=lambda _:write(1)))
