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
