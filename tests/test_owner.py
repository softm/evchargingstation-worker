import unittest
from datetime import datetime,timezone,timedelta
from scripts.collection_owner import choose

class TestOwner(unittest.TestCase):
    def test_change_owner(self):
        now = datetime.now(timezone.utc)
        recent = (now-timedelta(hours=1)).isoformat()
        self.assertEqual(choose('actions','auto',recent,now),'auto')
        self.assertEqual(choose('hold','auto',None,now),'idle')
        self.assertEqual(choose('cron','auto',recent,now),'idle')
        self.assertEqual(choose('cron','auto',(now-timedelta(days=1)).isoformat(),now),'full')
        self.assertRaises(ValueError,choose,'cron','status',recent,now)
        self.assertRaises(ValueError,choose,'unknown','auto',recent,now)
