from unittest import TestCase
from scripts.minute_day import check_baseline
from server.client import CollectionError
from datetime import datetime


class CleanBaseline(TestCase):
    def test_age_alone_does_not_qualify_a_cache(self):
        stamp='2027-01-02T11:00:00Z'
        now=int(datetime.fromisoformat(stamp).timestamp())+100
        cache=dict(statusCoverageAt=stamp, releaseId='abc', rows={'k': {'stat':'3'}})
        manifest=dict(statusCoverageAt=stamp, regions=[{'path':'releases/abc/regions/11.json'}],
                      totalChargers=1, mode='snapshot', freshnessThresholdSeconds=600)
        check_baseline(cache, manifest, now)
        held = cache | dict(rows={'k':{'_statusConflict': {'owner':'A'}}})
        with self.assertRaisesRegex(CollectionError,'UNRESOLVED_BASE'):
            check_baseline(held,manifest | dict(statusConflicts=1),now)
        check_baseline(held,manifest | dict(statusConflicts=1),now,diagnostic=True)
        with self.assertRaisesRegex(CollectionError,'INCONSISTENT_BASE'):
            check_baseline(held,manifest,now,diagnostic=True)
        for changes in [dict(statusConflicts=1),dict(statusRegressions=1),
                        dict(regions=[]),dict(totalChargers=2),dict(statusCoverageAt='2027-01-02T11:00:01Z')]:
            with self.assertRaises(CollectionError):
                check_baseline(cache,manifest|changes,now)
        for changes in [dict(releaseId='def'),dict(needsFullRefresh=True),
                        dict(rows={'k':{'_statusConflict': {'owner':'A'}}}),
                        dict(rows={'k':{'_statusRegressed':True}})]:
            with self.assertRaises(CollectionError):
                check_baseline(cache|changes,manifest,now)
        with self.assertRaisesRegex(CollectionError,'STALE_BASE'):
            check_baseline(cache,manifest,now+141)
