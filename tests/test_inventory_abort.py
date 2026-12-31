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

    def test_last_inventory_retry_after_header_resets_drains_parallel_pages(self):
        # #820: the third attempt for page 50 overlapped a later page.
        # A slow sibling must finish, and no fourth attempt is available.
        from collections import Counter
        from threading import Lock
        from urllib.error import URLError
        for outcome in ('ok', 'reset', 'changed'):
            with self.subTest(outcome=outcome):
                busy, retrying, overlap = Event(), Event(), Event()
                calls = Counter()
                lock = Lock()

                def opener(request, timeout):
                    page = int(parse_qs(urlsplit(request.full_url).query)['pageNo'][0])
                    with lock:
                        calls[page] += 1
                    total = 540
                    if page == 51:
                        busy.set()
                        self.assertTrue(retrying.wait(3))
                        overlap.wait(0.12)
                        busy.clear()
                    if page == 50:
                        if calls[page] == 1:
                            self.assertTrue(busy.wait(3))
                        if calls[page] == 2:
                            retrying.set()
                        if calls[page] == 3:
                            if busy.is_set():
                                overlap.set()
                            if outcome == 'changed':
                                total += 1
                        if calls[page] < 3 or outcome == 'reset':
                            error = ConnectionResetError()
                            error.ev_stage = 'headers'
                            raise URLError(error)
                    return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=page, totalCount=total,
                        items=dict(item=[dict(statId=str(page), chgerId='01')]*10))).encode())

                client = OpenDataClient('test', inventory_workers=2, page_size=10,
                                        status_page_size=10, network_retry_timeout=60,
                                        sleeper=lambda _: None, opener=opener)
                if outcome == 'ok':
                    batch = client.fetch_all('getChargerInfo')
                    self.assertEqual([r['statId'] for r in batch.items[::10]], list(map(str, range(1, 55))))
                    self.assertEqual(client.budget.used, 56)
                else:
                    with self.assertRaises(CollectionError) as caught:
                        client.fetch_all('getChargerInfo')
                    self.assertEqual(caught.exception.code,
                                     'NETWORK_ERROR' if outcome == 'reset' else 'INCONSISTENT_PAGES')
                self.assertFalse(overlap.is_set())
                self.assertEqual(calls[50], 3)
                self.assertEqual(client.budget.retries, 2)
                self.assertEqual(client.budget.used, sum(calls.values()))

    def test_simultaneous_header_resets_serialize_or_stop_after_terminal_failure(self):
        from collections import Counter
        from threading import Barrier, Lock
        for fail in (False, True):
            with self.subTest(fail=fail):
                barrier, exclusive = Barrier(2, timeout=3), Lock()
                seen = Counter()
                final = []

                def opener(request, timeout):
                    page = int(parse_qs(urlsplit(request.full_url).query)['pageNo'][0])
                    seen[page] += 1
                    if page in (2, 3):
                        if seen[page] <= 2:
                            barrier.wait()
                            error = ConnectionResetError()
                            error.ev_stage = 'headers'
                            raise error
                        self.assertTrue(exclusive.acquire(blocking=False))
                        try:
                            final.append(page)
                            if fail:
                                raise ConnectionResetError()
                        finally:
                            exclusive.release()
                    return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=page, totalCount=40,
                        items=dict(item=[dict(statId=str(page), chgerId='01')]*10))).encode())

                client = OpenDataClient('test', inventory_workers=2, page_size=10,
                                        status_page_size=10, network_retry_timeout=60,
                                        sleeper=lambda _: None, opener=opener)
                if fail:
                    with self.assertRaises(CollectionError) as caught:
                        client.fetch_all('getChargerInfo')
                    self.assertEqual(caught.exception.code, 'NETWORK_ERROR')
                    self.assertEqual(len(final), 1)
                    self.assertNotIn(4, seen)
                    self.assertEqual((client.budget.used, client.budget.retries), (6, 3))
                else:
                    self.assertEqual(client.fetch_all('getChargerInfo').total_count, 40)
                    self.assertCountEqual(final, [2, 3])
                    self.assertEqual((client.budget.used, client.budget.retries), (8, 4))

    def test_two_distinct_inventory_resets_limit_new_pages_for_this_batch_only(self):
        from collections import Counter
        from threading import Barrier, Lock
        from unittest.mock import patch
        from server.client import _InventoryGate

        gates = []
        def gate(workers):
            gates.append(_InventoryGate(workers))
            return gates[-1]

        for fail in (False, True):
            with self.subTest(fail=fail):
                calls = Counter()
                first = Barrier(3, timeout=4)
                reset = Barrier(3, timeout=4)
                lock = Lock()
                clean = False
                def opener(request, timeout):
                    page = int(parse_qs(urlsplit(request.full_url).query)['pageNo'][0])
                    with lock:
                        calls[page] += 1
                        attempt = calls[page]
                    if not clean:
                        if page in (2,3,4) and attempt == 1:
                            first.wait()
                        if page in (2,3) and attempt == 1:
                            error = ConnectionResetError()
                            error.ev_stage = 'headers'
                            raise error
                        if page in (2,3,4):
                            reset.wait()
                        if page > 4:
                            with gates[-1].condition:
                                self.assertLessEqual(gates[-1].active, 2)
                        if fail and page == 8:
                            error = ConnectionResetError()
                            error.ev_stage = 'headers'
                            raise error
                    return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=page, totalCount=80,
                        items=dict(item=[dict(statId=str(page), chgerId='01')]*10))).encode())

                client = OpenDataClient('test', inventory_workers=3, page_size=10,
                                        status_page_size=10, network_retry_timeout=60,
                                        sleeper=lambda _:None, opener=opener)
                with patch('server.client._InventoryGate', side_effect=gate):
                    if fail:
                        with self.assertRaises(CollectionError) as errors:
                            client.fetch_all('getChargerInfo')
                        self.assertEqual(errors.exception.code, 'NETWORK_ERROR')
                        self.assertEqual(calls[8], 3)
                    else:
                        batch = client.fetch_all('getChargerInfo')
                        self.assertEqual([x['statId'] for x in batch.items[::10]], list(map(str, range(1,9))))
                    self.assertEqual(gates[-1].limit, 2)
                    self.assertEqual(client.budget.used, sum(calls.values()))
                    self.assertEqual(client.budget.retries, 4 if fail else 2)
                    clean = True
                    self.assertEqual(client.fetch_all('getChargerInfo').total_count, 80)
                    self.assertEqual(gates[-1].limit, 3)

    def test_single_page_repeated_reset_does_not_reduce_parallelism(self):
        from server.client import _InventoryGate
        gate = _InventoryGate(3)
        gate.header_reset(5)
        gate.header_reset(5)
        self.assertEqual(gate.limit, 3)
