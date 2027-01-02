from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock
from scripts.production_holds import recheck
from server.client import Batch, CallBudget, Page, CollectionError, iso
from server.collector import record_key


class ProductionHolds(TestCase):
    def setUp(self):
        self.now = datetime(2027,1,2,10,tzinfo=timezone.utc)
        self.client = Mock(budget=CallBudget(100,3000), clock=lambda: self.now)
        self.raw = dict(statId='A', chgerId='01', stat='3', statUpdDt='20270102090000',
                        delYn='N', busiId='LU')
        self.key = record_key(self.raw)
        row = dict(self.raw, _statusConflict=dict(owner='LU',stamp='2027-01-02T00:00:00Z'))
        self.state = dict(rows={self.key:row}, statusCoverageAt=iso(self.now))

    def tick(self, *items, gap=305, count=None, page=1, delta=None, failure=None):
        self.now += timedelta(seconds=gap)
        incoming = delta or []
        batch = Batch(incoming,self.now,self.now,len(incoming),1)
        self.client._page.side_effect = failure
        self.client._page.return_value = Page(list(items),len(items) if count is None else count,page)
        old = self.state
        copy = deepcopy(old)
        self.state = dict(old,rows=old['rows'].copy(),statusCoverageAt=iso(self.now))
        result = recheck(old,self.state,batch,self.client)
        self.assertEqual(copy,old)
        self.assertEqual(self.state['statusCoverageAt'],iso(batch.started_at))
        return result

    def test_three_production_cycles_only_and_no_source_clock_change(self):
        for number in [1,2]:
            self.assertEqual(self.tick(self.raw)['round'+str(number)],1)
            self.assertIn('_statusConflict',self.state['rows'][self.key])
        self.assertEqual(self.tick(self.raw)['confirmed'],1)
        self.assertEqual(self.state['rows'][self.key],self.raw)
        self.assertEqual(self.tick(self.raw),{})
        self.assertEqual(self.client._page.call_count,3)
        self.client._page.assert_called_with('getChargerInfo',1,dict(statId='A'))

    def test_breaks_reset_evidence(self):
        for args,kw in [([],{}),([self.raw,self.raw],{}),([self.raw],dict(count=2)),
                        ([self.raw],dict(page=2)),([self.raw],dict(delta=[self.raw])),
                        ([self.raw],dict(gap=30)),([self.raw],dict(gap=700)),
                        ([],dict(failure=CollectionError('NETWORK_ERROR','offline')))]+[
                        ([dict(self.raw,**bad)],{}) for bad in [
                        dict(stat='2'),dict(busiId='other'),dict(delYn='Y'),dict(statId='B'),
                        dict(statUpdDt='20270102085959'),dict(statUpdDt='20270102090100')]]:
            with self.subTest(args=args,kw=kw):
                self.setUp()
                self.tick(self.raw)
                self.tick(self.raw)
                self.tick(*args,**kw)
                self.tick(self.raw)
                self.assertIn('_statusConflict',self.state['rows'][self.key])

    def test_tight_budget_and_late_batch_keep_the_hold(self):
        self.client.budget=CallBudget(1,1)
        self.tick(self.raw)
        self.client._page.assert_not_called()
        self.client.budget=CallBudget()
        self.tick(self.raw,gap=390)
        self.client._page.assert_not_called()
        self.assertIn('_statusConflict',self.state['rows'][self.key])

    def test_1623_retry_only_transport_once_under_same_ledger(self):
        import io, json
        from urllib.error import HTTPError
        from server.client import OpenDataClient
        payload = json.dumps(dict(resultCode='00',pageNo=1,totalCount=1,
                                  items=dict(item=[self.raw]))).encode()
        for errors, calls, verified in [([TimeoutError()],2,True),
                ([TimeoutError(),ConnectionResetError()],2,False),
                ([HTTPError('test',429,'slow down',{},io.BytesIO())],1,False)]:
            self.setUp()
            transport = Mock(side_effect=errors+[io.BytesIO(payload)])
            self.client = OpenDataClient('test', budget=CallBudget(100,1000),
                    clock=lambda:self.now, sleeper=lambda _:None, opener=transport)
            self.now += timedelta(seconds=310)
            batch = Batch([],self.now,self.now,0,1)
            state = dict(self.state,rows=self.state['rows'].copy(),statusCoverageAt=iso(self.now))
            result = recheck(self.state,state,batch,self.client)
            self.assertEqual((self.client.budget.used,self.client.budget.retries),(calls,calls-1))
            self.assertEqual(bool(result.get('round1')),verified)
            self.assertIn('_statusConflict',state['rows'][self.key])
            self.assertEqual((self.client.retries,self.client.timeout),(2,30))
