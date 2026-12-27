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

    def test_same_input_projection(self):
        from scripts.shadow import comparison
        from server.client import Batch
        from server.collector import record_key
        t=datetime.now(timezone.utc)
        raw=dict(statId='S1',chgerId='01',stat='2',statUpdDt='20261228001000',other='excluded')
        state=dict(rows={record_key(raw):raw})
        data=comparison(state,state,Batch([raw],t,t,1,1))
        self.assertNotIn('other',data['input'][0])
        self.assertEqual(data['expected'][0][:3],['S1','01','2'])
