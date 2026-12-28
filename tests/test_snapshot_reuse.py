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
