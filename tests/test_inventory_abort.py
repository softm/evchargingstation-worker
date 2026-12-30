import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit

from server.client import CallBudget, CollectionError, OpenDataClient


class InventoryAbort(TestCase):
    def test_stop_queued_pages_without_masking_failure_or_erasing_attempts(self):
        for reason, attempts in [('NETWORK_ERROR', 5), ('INCONSISTENT_PAGES', 3)]:
            with self.subTest(reason=reason), TemporaryDirectory() as tmp:
                ledger = Path(tmp) / 'budget.json'
                budget = CallBudget(20, 20, ledger=ledger)
                second_started, unexpected = Event(), Event()
                failing = True
                seen = []

                def opener(request, timeout):
                    number = int(parse_qs(urlsplit(request.full_url).query)['pageNo'][0])
                    total = 60
                    seen.append(number)
                    if failing:
                        if number == 2:
                            second_started.set()
                            # Hold the earlier page while page 3 fails out of order.
                            unexpected.wait(0.3)
                        elif number == 3:
                            self.assertTrue(second_started.wait(2))
                            if reason == 'NETWORK_ERROR':
                                raise ConnectionResetError()
                            total += 1
                        elif number > 3:
                            unexpected.set()
                    item = dict(statId=str(number), chgerId='01')
                    return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=number,
                        totalCount=total, items=dict(item=[item]*10))).encode())

                client = OpenDataClient('test', inventory_workers=2, page_size=10,
                                        sleeper=lambda _: None, budget=budget, opener=opener)
                with self.assertRaises(CollectionError) as caught:
                    client.fetch_all('getChargerInfo')
                self.assertEqual(caught.exception.code, reason)
                self.assertFalse(unexpected.is_set(), seen)
                self.assertEqual((budget.used, budget.retries), (attempts, attempts-3))
                self.assertEqual(json.loads(ledger.read_text())['calls'], attempts)
                failing = False
                batch = client.fetch_all('getChargerInfo')
                self.assertEqual([r['statId'] for r in batch.items[::10]], list('123456'))
                self.assertEqual(json.loads(ledger.read_text())['calls'], attempts+6)

    def test_terminal_failure_stops_sibling_retries_and_preserves_cause(self):
        # #742: a later inventory page was still connecting when another
        # exhausted its attempts. Its timeout must not start another request.
        from unittest.mock import patch
        for cause in ('NETWORK_ERROR', 'INCONSISTENT_PAGES'):
            with self.subTest(cause=cause), TemporaryDirectory() as tmp:
                ledger = Path(tmp) / 'calls.json'
                budget = CallBudget(20, 20, ledger=ledger)
                aborted, started = Event(), Event()
                calls = []

                def opener(request, timeout):
                    page = int(parse_qs(urlsplit(request.full_url).query)['pageNo'][0])
                    calls.append(page)
                    total = 40
                    if page == 2:
                        started.set()
                        self.assertTrue(aborted.wait(2))
                        raise TimeoutError()
                    if page == 3:
                        self.assertTrue(started.wait(2))
                        if cause == 'NETWORK_ERROR':
                            raise ConnectionResetError()
                        total += 1
                    return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=page,
                        totalCount=total, items=dict(item=[dict(statId='A', chgerId='01')]*10))).encode())

                client = OpenDataClient('test', inventory_workers=2, page_size=10,
                                        sleeper=lambda _: None, budget=budget, opener=opener)
                with patch('server.client.Event', return_value=aborted), self.assertRaises(CollectionError) as error:
                    client.fetch_all('getChargerInfo')
                self.assertEqual(error.exception.code, cause)
                self.assertEqual(calls.count(2), 1, calls)
                self.assertNotIn(4, calls)
                count = 5 if cause == 'NETWORK_ERROR' else 3
                self.assertEqual((budget.used, budget.retries), (count, count-3))
                self.assertEqual(json.loads(ledger.read_text())['calls'], count)
