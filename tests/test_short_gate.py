from unittest import TestCase
from scripts.minute_day import short_pass

class ShortGate(TestCase):
    def test_only_clean_complete_probe_opens_day(self):
        report = dict(attempted=5, successful=5, invalid=[], coverageBreaks=0,
                      brokenIntervals=0, corrections=0, baseConflicts=0,
                      baseRegressions=0, unverifiedInventoryEvents=0,
                      requestErrors=0, requestTimingOK=True)
        self.assertTrue(short_pass(report))
        for key in report:
            self.assertFalse(short_pass(dict(report, **{key: 0 if report[key] else 1})), key)

    def test_preflight_no_request_and_no_credentials(self):
        from scripts import probe_ready
        from unittest.mock import patch
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as tmp, patch.object(probe_ready, 'HTTPSConnection') as factory:
            path = Path(tmp)/'outputs'
            with patch.dict('os.environ', GITHUB_OUTPUT=str(path)):
                self.assertEqual(probe_ready.main(), 0)
                self.assertFalse(path.exists())
                factory.return_value.connect.side_effect = TimeoutError()
                self.assertEqual(probe_ready.main(), 1)
                self.assertEqual(path.read_text(), 'unavailable=true\n')
                factory.return_value.request.assert_not_called()
                self.assertEqual(factory.return_value.close.call_count, 2)

    def test_first_feed_must_cover_response(self):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import Mock, patch
        from scripts import minute_day as day
        now = datetime(2026,12,31,12,tzinfo=timezone.utc)
        ctx = dict(freshStart=True, coverage=day.iso(now-timedelta(seconds=140)), samples=[])
        with patch.object(day,'utcnow',return_value=now), patch.object(day,'complete_feed') as get, patch.object(day,'ingest') as ingest:
            get.return_value = day.Batch([],now,now+timedelta(seconds=41),0,1)
            with self.assertRaisesRegex(day.CollectionError, 'STATUS_GAP'):
                day.collect_slot(ctx,Mock(),None,0,dict(slot=0))
            ingest.assert_not_called()
            get.reset_mock()
            get.return_value = day.Batch([],now,now+timedelta(seconds=4),0,1)
            day.collect_slot(ctx,Mock(),None,0,dict(slot=0))
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.args[1], 3)
            self.assertEqual(ctx['coverage'], day.iso(now))

    def test_hold_diagnostic_never_certifies_stale_or_wrong_identity(self):
        from scripts.hold_check import classify_hold
        from server.client import Batch, iso, utcnow
        now = utcnow()
        prior = '2026-12-30T06:00:00Z'
        event = dict(statId='A', chgerId='01', operator='AA', inventoryOperator='AA',
                     inventoryTime=prior, sourceTime=prior, status='2')
        row = dict(statId='A', chgerId='01', busiId='AA', stat='2', delYn='N',
                   statUpdDt='20261230150000', _observedAt=iso(now))
        rec = lambda **change: classify_hold(event, Batch([dict(row, **change)],now.replace(microsecond=0),now,1,1))['result']
        self.assertEqual(rec(), 'repeat')
        self.assertEqual(rec(stat='3'), 'reversal')
        self.assertEqual(rec(busiId='BB'), 'unverified')
        self.assertEqual(rec(statUpdDt='20261230150100'), 'newer')

    def test_check_all_conflicts_once_per_station_without_overrun(self):
        from scripts.hold_check import observe_holds
        from unittest.mock import Mock, patch
        from server.client import CallBudget
        import time
        client = Mock(budget=CallBudget(2, 2), retries=0)
        client.fetch_all.side_effect = lambda *_a, **_kw: client.budget.consume('getChargerInfo')
        events = {i: dict(statId=s) for i,s in enumerate(['A','B','A','C'])}
        with patch('scripts.hold_check.classify_hold', return_value=dict(result='repeat')):
            self.assertEqual(observe_holds(events,client,1,time.time()+60),dict(repeat=3,deferred=1))
            self.assertEqual(client.fetch_all.call_count, 2)
            self.assertNotIn('stationChecks',events[3])
            self.assertEqual(events[2]['stationChecks'][0]['slot'],1)

    def test_scoped_correction_keeps_national_input_separate(self):
        from scripts.minute_day import station_followup, Observation
        from server.client import Batch, CollectionError, iso, utcnow
        from unittest.mock import Mock
        import time
        now = utcnow()
        event = dict(slot=1,statId='AB',chgerId='01')
        audit = Observation([event],2)
        row = dict(statId='AB',chgerId='01',busiId='A',stat='3',
                   statUpdDt='20261230150000', _observedAt=iso(now))
        client = Mock()
        client.fetch_all.return_value = Batch([row], now, now,1,1)
        station_followup(client,audit,time.time()+60,{})
        client.fetch_all.assert_called_once_with('getChargerStatus',statId='AB',period=10)
        self.assertEqual(audit.evidence[0][0], 'station')
        client.fetch_all.return_value = Batch([dict(row,statId='CD')],now,now,1,1)
        with self.assertRaisesRegex(CollectionError,'STATION_SCOPE'):
            station_followup(client,audit,time.time()+60,{})
        self.assertEqual(len(audit.evidence),1)

    def test_rotate_deferred_stations_and_stop_after_three_distinct_minutes(self):
        from scripts.hold_check import observe_holds, hold_summary
        from unittest.mock import Mock, patch
        from server.client import CallBudget
        import time
        holds = {s: dict(statId=s) for s in 'ABCDE'}
        samples = []
        with patch('scripts.hold_check.classify_hold', return_value=dict(result='repeat')):
            for slot in range(5):
                samples.append(dict(slot=slot, ok=True))
                client = Mock(budget=CallBudget(3, 3), retries=0)
                client.fetch_all.side_effect = lambda *_a, **_kw: client.budget.consume('getChargerInfo')
                observe_holds(holds, client, slot, time.time()+60)
                self.assertEqual(client.fetch_all.call_count, 3)
                if slot == 1:
                    self.assertTrue(all(h.get('stationChecks') for h in holds.values()))
        self.assertEqual(hold_summary(holds, samples), dict(unchanged=5))
        self.assertEqual(observe_holds(holds, Mock(), 5, time.time()+60), {})
        samples[0]['retries'] = 1
        self.assertEqual(hold_summary(holds, samples), dict(incomplete=3, unchanged=2))

    def test_station_evidence_is_not_a_national_release(self):
        from scripts.hold_check import hold_summary
        samples = [dict(slot=i, ok=True) for i in range(3)]
        readings = [dict(slot=i, result='newer', sourceTime='t', status='2') for i in range(3)]
        holds = {'A': dict(stationChecks=readings)}
        self.assertEqual(hold_summary(holds, samples), dict(newerConsistent=1))
        readings[2]['status'] = '3'
        self.assertEqual(hold_summary(holds, samples), dict(unconfirmed=1))
        readings[2]['result'] = 'reversal'
        self.assertEqual(hold_summary(holds, samples), dict(reversal=1))
        readings.pop()
        self.assertEqual(hold_summary(holds, samples), dict(incomplete=1))

    def test_probe_distributes_five_stations_without_spending_last_attempt(self):
        from scripts.hold_check import observe_holds, hold_summary
        from scripts.minute_day import PROBE_SLOTS
        from server.client import CallBudget
        from unittest.mock import Mock, patch
        import time
        holds = {s: dict(statId=s) for s in 'ABCDE'}
        samples = []
        with patch('scripts.hold_check.classify_hold', return_value=dict(result='repeat')):
            for slot in range(PROBE_SLOTS):
                budget = CallBudget(6, 6)
                budget.consume('getChargerStatus')
                client = Mock(budget=budget, retries=1)
                client.fetch_all.side_effect = lambda op, **kw: budget.consume(op)
                observe_holds(holds, client, slot, time.time()+60, remaining_slots=PROBE_SLOTS-slot)
                self.assertEqual(budget.used, 4)
                samples.append(dict(slot=slot, ok=True))
        self.assertEqual(hold_summary(holds, samples), {'unchanged': 5})

    def test_last_station_can_retry_but_request_error_still_blocks(self):
        from scripts.hold_check import observe_holds, hold_summary
        from scripts.minute_day import request_summary, DATES, KST, ShadowClient
        from datetime import datetime
        from server.client import CallBudget, iso
        from unittest.mock import patch
        import json, io
        now = datetime.fromisoformat(DATES[0]).replace(hour=10, tzinfo=KST)
        tick = now.timestamp()
        budget = CallBudget(6, 6)
        budget.consume('getChargerStatus')
        def opener(req, timeout):
            if budget.used == 5:
                error = ConnectionResetError()
                error.ev_stage = 'headers'
                raise error
            s = 'ABCD'[min(3, budget.used-2)]
            row = dict(statId=s, chgerId='01', busiId='OP', delYn='N', stat='2',
                       statUpdDt=now.strftime('%Y%m%d%H%M%S'))
            return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=1, totalCount=1,
                                              items=dict(item=[row]))).encode())
        client = ShadowClient('fixture', retries=1, budget=budget, clock=lambda:now,
                              sleeper=lambda _:None, opener=opener)
        client.request_trace = [dict(operation='getChargerStatus', page=1, attempt=1,
                                     start=tick, response=tick, finish=tick)]
        holds = {s: dict(statId=s, chgerId='01', operator='OP', inventoryOperator='OP',
                         status='2', sourceTime=iso(now), inventoryTime=iso(now)) for s in 'ABCDE'}
        with patch('time.time', return_value=tick):
            result = observe_holds(holds, client, 0, tick+60, remaining_slots=1)
        self.assertEqual(result, {'repeat':4, 'deferred':1})
        self.assertEqual((budget.used,budget.retries), (6,1))
        self.assertNotIn('stationChecks', holds['E'])
        trace = client.request_trace
        self.assertEqual((trace[4]['kind'],trace[4]['stage'],trace[5]['attempt']), ('reset','headers',2))
        samples = [dict(slot=0, ok=True, calls=6, requests=trace)]
        self.assertFalse(request_summary(samples, tick, [])['requestTimingOK'])
        self.assertEqual(hold_summary(holds, samples), {'incomplete':5})
