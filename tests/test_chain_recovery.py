import json
from unittest import TestCase
from scripts.next_collection import REPO, WORKFLOW, successor


class ChainRecovery(TestCase):
    def handoff(self, stale, *, detail=None, later=None, changed=False, disabled=False):
        me = dict(id=42, run_number=1587, head_sha='main-sha', head_branch='main',
                  status='in_progress', run_attempt=1, path='.github/workflows/collect-and-deploy.yml')
        old = dict(me, id=41, run_number=1586, status='completed')
        self.posts, self.wait = [], []
        def api(route, *args):
            if route == WORKFLOW+'/dispatches':
                self.posts.append(args)
                return b''
            if route == WORKFLOW:
                return json.dumps(dict(state='disabled_manually' if disabled and self.wait else 'active'))
            if route.endswith('/commits/main'):
                return json.dumps(dict(sha='moved' if changed else 'main-sha'))
            if route == 'repos/'+REPO+'/actions/runs/42':
                return json.dumps(me | (detail or {}))
            self.assertIn(WORKFLOW+'/runs?', route)
            rows = [old] if stale=='missing' else [dict(me,status=stale),old]
            if self.wait and later:
                rows.insert(0,dict(me,id=43,run_number=1588,status=later))
            return json.dumps(dict(workflow_runs=rows))
        return successor('2027-01-02T06:01:47Z',42,lambda:1798869901,self.wait.append,api,standby=True)

    def test_1587_confirm_by_id_when_list_omits_or_mislabels_current(self):
        for stale in ('missing', 'completed', 'pending'):
            self.assertEqual(self.handoff(stale),'requested')
            self.assertEqual(len(self.posts),1)
            self.assertIn('inputs[due_epoch]=1798870007',self.posts[0])
            self.assertGreaterEqual(len(self.wait),1)
    def test_no_post_after_successor_or_changed_ownership(self):
        for change in [dict(later=s) for s in ('pending','queued','in_progress','completed')]+[
            dict(disabled=True),dict(changed=True),dict(detail=dict(run_attempt=2)),
            dict(detail=dict(status='completed')),dict(detail=dict(id=1)),
            dict(detail=dict(head_branch='other')),dict(detail=dict(path='other'))]:
            self.handoff('missing',**change)
            self.assertFalse(self.posts,change)
