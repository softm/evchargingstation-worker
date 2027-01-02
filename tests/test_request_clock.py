import io
import json
import os
from unittest import TestCase
from unittest.mock import Mock, patch

from scripts import minute_day as day
from scripts.status_recovery import ShadowClient
from server.client import CollectionError

BASE = 1798698600
EMPTY = b'{"resultCode":"00","pageNo":1,"totalCount":0,"items":{"item":[]}}'


class RequestClock(TestCase):
    def client(self, opener):
        client = ShadowClient('private-key', status_page_size=9999, network_retry_timeout=10,
                              timeout=12, retries=1, opener=opener, sleeper=lambda _: None)
        client.request_trace = []
        client.request_deadline = BASE + 60
        return client

    def test_expired_retry_does_not_spend_next_minute(self):
        clock = [BASE + 58]
        def interrupted(*args, **kwargs):
            clock[0] += 3
            raise ConnectionResetError('private-message')

        opener = Mock(side_effect=interrupted)
        client = self.client(opener)
        with patch('time.time', side_effect=lambda: clock[0]), self.assertRaises(CollectionError) as fail:
            client.fetch_all('getChargerStatus', period=2)
        self.assertEqual(fail.exception.code, 'NETWORK_ERROR')
        self.assertEqual(client.request_trace[0]['retryBlocked'], 'SLOT_OVERRUN')
        self.assertEqual((opener.call_count, client.budget.used, client.budget.retries), (1, 1, 0))
        self.assertEqual(client.request_trace[0]['kind'], 'reset')
        self.assertEqual(client.request_trace[0]['finish'], BASE + 61)

    def test_late_page_does_not_open_or_charge(self):
        opener = Mock()
        client = self.client(opener)
        with patch('time.time', return_value=BASE+60), self.assertRaises(CollectionError) as fail:
            client._page('getChargerStatus', 2, {'period':2})
        self.assertEqual(fail.exception.code, 'SLOT_OVERRUN')
        opener.assert_not_called()
        self.assertEqual(client.budget.used, 0)
        self.assertEqual(client.request_trace, [])

    def test_failed_and_successful_page_attempts_survive_batch_copy(self):
        opener = Mock(side_effect=[TimeoutError('private-message'), io.BytesIO(EMPTY)])
        client = self.client(opener)
        with patch('time.time', return_value=BASE):
            client.fetch_all('getChargerStatus', period=2)
        trace = client.request_trace
        self.assertEqual([r['attempt'] for r in trace], [1, 2])
        self.assertEqual([r['rows'] for r in trace], [9999, 5000])
        self.assertEqual(trace[0]['kind'], 'timeout')
        self.assertNotIn('response', trace[0])
        self.assertEqual(trace[1]['response'], BASE)
        self.assertEqual(trace[1]['finish'], BASE)
        self.assertNotIn('private', json.dumps(trace))

    def test_reset_stage_and_identity_redaction(self):
        for where, stage in [('connect', 'connect'), ('getresponse', 'headers')]:
            client = self.client(None)
            from urllib.request import urlopen
            client.opener = urlopen
            def connected(conn):
                if where == 'connect':
                    raise ConnectionResetError('private-message')
                conn.sock = Mock()
            with patch.dict(os.environ, {}, clear=True), patch('time.time', return_value=BASE), \
                    patch('server.client.API_BASE', 'https://example.invalid'), \
                    patch('socket.create_connection', side_effect=AssertionError('network')), \
                    patch('http.client.HTTPSConnection.connect', connected), \
                    patch('http.client.HTTPSConnection.getresponse', side_effect=ConnectionResetError('private')), \
                    self.assertRaises(CollectionError):
                client._page('getChargerInfo', 2, {'statId':'private-id'})
            self.assertEqual([(x['stage'],x['kind']) for x in client.request_trace], [(stage,'reset')]*2)
            self.assertEqual(client.connect_timeouts, [])
            self.assertNotIn('private', json.dumps(client.request_trace))

    def test_actual_attempt_gaps_and_kst_boundary(self):
        midnight = day.datetime.fromisoformat(day.DATES[1]).replace(tzinfo=day.KST).timestamp()
        anchor = midnight - 61
        def row(t):
            return dict(operation='getChargerStatus', page=1, attempt=1, start=t,
                        response=t+0.1, finish=t+0.2)
        data = [dict(start=anchor+i*60, calls=1, requests=[row(anchor+i*60)]) for i in range(3)]
        report = day.request_summary(data, anchor, [{'next':1}])
        self.assertEqual(report['requestHandoffGaps'], [60])
        self.assertEqual(report['kstCalls'], {day.DATES[0]:2, day.DATES[1]:1})
        self.assertTrue(report['requestTimingOK'])
        data[1]['requests'][0] = row(midnight+1)
        report = day.request_summary(data, anchor, [{'next':1}])
        self.assertEqual(report['requestHandoffGaps'], [62])
        self.assertEqual(report['kstCalls'], {day.DATES[0]:1, day.DATES[1]:2})
        self.assertFalse(report['requestTimingOK'])
        for bad in [[], [row(midnight-1),row(midnight-1)], [dict(row(midnight-1),finish=midnight-2)],
                    [dict(row(midnight-1),kind='timeout')]]:
            data[1]['requests'] = bad
            self.assertFalse(day.request_summary(data,anchor,[])['requestTimingOK'])
