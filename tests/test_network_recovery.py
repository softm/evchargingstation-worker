import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

from server.client import OpenDataClient, CollectionError, CallBudget


class CollectionRecovery(unittest.TestCase):
    def test_connection_setup_does_not_split_recovered_status_page(self):
        import io, json
        from urllib.error import URLError
        from urllib.parse import urlsplit, parse_qs
        from server.client import _StatusConnectTimeout

        for size, attempts in [(7500, 3), (9999, 2)]:
            with self.subTest(size=size):
                budget = CallBudget(attempts, attempts)
                requested = []
                def respond(request, timeout):
                    query = parse_qs(urlsplit(request.full_url).query)
                    limit = int(query['numOfRows'][0])
                    requested.append(limit)
                    if len(requested) < attempts:
                        raise URLError(_StatusConnectTimeout())
                    rows = [dict(statId='S', chgerId=str(i)) for i in range(min(limit, 6000))]
                    return io.BytesIO(json.dumps(dict(resultCode='00', pageNo=1,
                        totalCount=6000, items=dict(item=rows))).encode())
                client = OpenDataClient('test', status_page_size=size, budget=budget,
                    network_retry_timeout=60, retries=attempts-1, opener=respond, sleeper=lambda _: None)
                client.request_trace = []
                batch = client.fetch_all('getChargerStatus', period=7)
                self.assertEqual((len(batch.items), batch.pages), (6000, 1))
                self.assertEqual(requested, [size] * attempts)
                self.assertEqual([r['rows'] for r in client.request_trace], requested)
                self.assertEqual([r.get('stage') for r in client.request_trace],
                                 ['connect'] * (attempts-1) + [None])
                self.assertEqual((budget.used, budget.retries), (attempts, attempts-1))

    def test_setup_timeout_then_read_failure_still_reduces_page_size(self):
        from server.client import _StatusConnectTimeout
        client = OpenDataClient('test', status_page_size=7500, network_retry_timeout=60,
            opener=Mock(side_effect=[_StatusConnectTimeout(), TimeoutError(), TimeoutError()]),
            sleeper=lambda _: None)
        client.request_trace = []
        with self.assertRaisesRegex(CollectionError, 'NETWORK_ERROR'):
            client.fetch_all('getChargerStatus', period=7)
        self.assertEqual([r['rows'] for r in client.request_trace], [7500, 7500, 5000])
        self.assertEqual(client.connect_timeouts, [1])
        self.assertEqual((client.budget.used, client.budget.retries), (3, 2))

    def test_budget_and_page_timeout(self):
        for override, expected in [(None, [30, 30, 30]), (60, [30, 60, 60])]:
            budget = Mock()
            opener = Mock(side_effect=TimeoutError())
            client = OpenDataClient("test", budget=budget, opener=opener,
                                    network_retry_timeout=override, sleeper=lambda _: None)
            with self.assertRaises(CollectionError) as failure:
                client._page("getChargerStatus", 1, {})
            self.assertEqual(failure.exception.code, "NETWORK_ERROR")
            self.assertEqual([c.kwargs["timeout"] for c in opener.call_args_list], expected)
            self.assertEqual(budget.consume.call_count, 3)

    def test_three_status_timeouts_leave_room_for_checkpoint_recovery(self):
        opener=Mock(side_effect=TimeoutError())
        client=OpenDataClient("test", opener=opener, status_page_size=7500,
                              network_retry_timeout=60, sleeper=lambda _: None)
        with self.assertRaises(CollectionError):
            client.fetch_all("getChargerStatus",period=7)
        self.assertEqual([c.kwargs["timeout"] for c in opener.call_args_list],[30,30,20])
        self.assertEqual(client.page_size,9999)

    def test_no_retry_for_forbidden(self):
        opener = Mock(side_effect=HTTPError("https://example.org", 403, "Forbidden", {}, None))
        client = OpenDataClient("test", opener=opener, network_retry_timeout=60)
        with self.assertRaises(CollectionError):
            client._page("getChargerInfo", 1, {})
        self.assertEqual(opener.call_count, 1)

    def test_status_downsize_stays_local_and_consistent(self):
        import io, json
        from urllib.parse import urlsplit, parse_qs
        def page(num, size, total):
            return io.BytesIO(json.dumps(dict(resultCode="00", pageNo=num, totalCount=total,
                items=dict(item=[{"statId":"ST01","chgerId":"01"}]*size))).encode())
        for fail_at, responses, sizes in (
            (1,[TimeoutError(),page(1,5000,5001),page(2,1,5001)],[7500,5000,5000]),
            (2,[page(1,7500,7501),TimeoutError(),page(2,1,7501)],[7500,7500,7500]),
            (1,[TimeoutError(),page(1,2500,2501),page(2,1,2501)],[5000,2500,2500]),
            (2,[page(1,5000,5001),TimeoutError(),page(2,1,5001)],[5000,5000,5000])):
            budget=Mock()
            opener=Mock(side_effect=responses+[page(1,1,1)])
            client=OpenDataClient("test",budget=budget,opener=opener,sleeper=lambda _: None,
                                  status_page_size=sizes[0],network_retry_timeout=60)
            batch=client.fetch_all("getChargerStatus",period=7)
            self.assertEqual((len(batch.items),batch.pages),(sizes[-1]+1,2))
            client.fetch_all("getChargerInfo")
            qs=[parse_qs(urlsplit(c.args[0].full_url).query) for c in opener.call_args_list]
            self.assertEqual([int(q["numOfRows"][0]) for q in qs],sizes+[9999])
            self.assertEqual([int(q["pageNo"][0]) for q in qs],[1,fail_at,2,1])
            self.assertEqual(budget.consume.call_count,4)
            self.assertEqual(client.page_size,9999)

    def test_cannot_afford_remaining_pages(self):
        import io, json
        for operation, workers in (("getChargerInfo", 3), ("getChargerInfo", 1),
                                   ("getChargerStatus", 1)):
            for run, day, code in ((2, 10, "RUN_BUDGET_EXCEEDED"),
                                   (10, 2, "DAILY_BUDGET_EXCEEDED")):
                with self.subTest(operation=operation, workers=workers, code=code):
                    budget = CallBudget(per_run=run, per_day=day)
                    page = dict(resultCode="00", pageNo=1, totalCount=21,
                                items=dict(item=[{"statId":"ST01","chgerId":"01"}]*10))
                    opener = Mock(return_value=io.BytesIO(json.dumps(page).encode()))
                    client = OpenDataClient("test", budget=budget, opener=opener,
                                            page_size=10, inventory_workers=workers)
                    with self.assertRaises(CollectionError) as failure:
                        client.fetch_all(operation)
                    self.assertEqual(failure.exception.code, code)
                    self.assertEqual((opener.call_count, budget.used), (1, 1))
                    self.assertEqual(budget.attempts, {operation: 1})

    def test_preflight_accounts_for_prior_calls_without_charging_twice(self):
        budget = CallBudget(per_run=100, per_day=1000)
        for i in range(954):
            if i % 100 == 0:
                budget.reset_run()
            budget.consume()
        budget.reset_run()
        budget.consume("getChargerInfo")
        with self.assertRaises(CollectionError) as failure:
            budget.check_pages(53)
        self.assertEqual(failure.exception.code, "DAILY_BUDGET_EXCEEDED")
        budget.check_pages(45)
        for _ in range(45):
            budget.consume("getChargerInfo")
        self.assertEqual(budget.used, 46)
        with self.assertRaises(CollectionError):
            budget.consume()

    def test_slow_first_page_completes_with_one_attempt(self):
        import io
        def respond(request, timeout):
            if timeout < 25:
                raise TimeoutError()
            return io.BytesIO(b'{"resultCode":"00","pageNo":1,"totalCount":0,"items":{"item":[]}}')
        client = OpenDataClient("test", opener=respond, status_page_size=7500,
                                network_retry_timeout=60, sleeper=lambda _: None)
        batch = client.fetch_all("getChargerStatus", period=7)
        self.assertEqual((batch.pages, client.budget.used, client.budget.retries), (1, 1, 0))


class StatusConnectionTests(unittest.TestCase):
    def test_connection_timeout_does_not_shorten_response_wait(self):
        from server.client import _StatusConnection, _RetryStatusConnection
        from unittest.mock import patch

        for cls, read_timeout, connect_timeout in ((_StatusConnection, 30, 8), (_StatusConnection, 20, 8),
                                                   (_StatusConnection, 4, 4), (_RetryStatusConnection, 30, 4),
                                                   (_RetryStatusConnection, 20, 4)):
            conn = cls("example.invalid", timeout=read_timeout)
            sock = Mock()

            def connect():
                self.assertEqual(conn.timeout, connect_timeout)
                conn.sock = sock

            with patch("http.client.HTTPSConnection.connect", side_effect=connect):
                conn.connect()
            self.assertEqual(conn.timeout, read_timeout)
            sock.settimeout.assert_called_once_with(read_timeout)

    def test_first_page_connect_limits_do_not_change_later_pages(self):
        import io
        import os
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from urllib.request import build_opener, ProxyHandler

        for operation, page, expected in (("getChargerStatus", 1, [8, 8, 8]),
                                          ("getChargerStatus", 2, [20, 30, 30]),
                                          ("getChargerInfo", 1, [8, 8, 8]),
                                          ("getChargerInfo", 2, [30, 60, 60])):
            timeouts = []

            def offline(conn):
                timeouts.append(conn.timeout)
                raise TimeoutError("test-private-value")

            client = OpenDataClient("test-private-key", status_page_size=7500,
                                    network_retry_timeout=60, sleeper=lambda _: None)
            log = io.StringIO()
            with patch.dict(os.environ, {"EV_COMPARE_INPUT": "true"}, clear=True), \
                    patch("server.client.API_BASE", "https://example.invalid"), \
                    patch("urllib.request._opener", build_opener(ProxyHandler({}))), \
                    patch("socket.create_connection", side_effect=AssertionError("unexpected network")), \
                    patch("http.client.HTTPSConnection.connect", offline), redirect_stdout(log):
                with self.assertRaises(CollectionError) as failure:
                    client._page(operation, page, {})
            # Later pages identify the connect phase without triggering rotation.
            rotation = [1, 2, 3] if operation == "getChargerStatus" and page == 1 else []
            self.assertEqual(client.connect_timeouts, rotation)
            self.assertEqual(timeouts, expected)
            self.assertEqual(failure.exception.code, "NETWORK_ERROR")
            self.assertEqual((client.budget.used, client.budget.retries), (3, 2))
            self.assertNotIn("test-private", log.getvalue())
            self.assertNotIn("serviceKey", log.getvalue())
            self.assertEqual(log.getvalue().count("stage connect"), 3)

    def test_auto_delta_shortens_only_consecutive_setup_retries(self):
        import io
        import os
        from contextlib import redirect_stdout
        from unittest.mock import patch

        for inventory, mixed, expected in ((False, False, [8, 4, 4]),
                                           (True, False, [8, 8, 8]),
                                           (False, True, [8, 4, 8])):
            client = OpenDataClient("offline", status_page_size=7500, network_retry_timeout=60,
                                    fast_connect_retry=True, sleeper=lambda _: None)
            if inventory:
                client.budget.consume("getChargerInfo")
            limits = []
            def offline(conn):
                limits.append(conn.timeout)
                if mixed and len(limits) == 2:
                    raise ConnectionResetError()
                raise TimeoutError()
            log = io.StringIO()
            with patch.dict(os.environ, {"EV_COMPARE_INPUT": "true"}, clear=True), \
                    patch("server.client.API_BASE", "https://example.invalid"), \
                    patch("http.client.HTTPSConnection.connect", offline), redirect_stdout(log):
                with self.assertRaises(CollectionError) as exc:
                    client._page("getChargerStatus", 1, {"period": 7})
            self.assertEqual(exc.exception.code, "NETWORK_ERROR")
            self.assertEqual(limits, expected)
            self.assertEqual(log.getvalue().count("seconds 4 timeout stage connect"),
                             0 if inventory or mixed else 2)
            self.assertEqual(client.connect_timeouts, [1, 3] if mixed else [1, 2, 3])
            self.assertEqual((client.budget.used, client.budget.retries), (3+inventory, 2))

    def test_parallel_inventory_bounds_late_page_connect_and_preserves_reads(self):
        import io
        import json
        from unittest.mock import patch
        for offline in (True, False):
            connects, reads = [], []

            def connected(conn):
                connects.append(conn.timeout)
                if offline and len(connects) > 1:
                    raise TimeoutError("connection failed")
                conn.sock = Mock()

            def respond(handler, connection, request, **kwargs):
                conn = connection("example.invalid", timeout=request.timeout)
                conn.connect()
                reads.append(conn.sock.settimeout.call_args.args[0])
                if len(reads) in (2, 3):
                    raise TimeoutError("late headers")
                first = len(reads) == 1
                body = dict(resultCode="00", totalCount=11, pageNo=1 if first else 2,
                            items=dict(item=[dict(id=i) for i in (range(10) if first else [10])]))
                result = io.BytesIO(json.dumps(body).encode())
                result.msg, result.code, result.info = "OK", 200, lambda: {}
                return result

            client = OpenDataClient("test", page_size=10, inventory_workers=3,
                                    status_page_size=7500, network_retry_timeout=60,
                                    sleeper=lambda _: None)
            with self.subTest(offline=offline), \
                    patch("server.client.API_BASE", "https://example.invalid"), \
                    patch("urllib.request.HTTPSHandler.do_open", respond), \
                    patch("http.client.HTTPSConnection.connect", connected), \
                    patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
                if offline:
                    with self.assertRaises(CollectionError) as failure:
                        client.fetch_all("getChargerInfo")
                    self.assertEqual(failure.exception.code, "NETWORK_ERROR")
                else:
                    self.assertEqual(client.fetch_all("getChargerInfo").total_count, 11)
                self.assertEqual(connects, [8, 8, 8, 8])
                self.assertEqual(reads, [30] if offline else [30, 30, 60, 60])
                self.assertEqual(client.connect_timeouts, [])
                self.assertEqual((client.budget.used, client.budget.retries), (4, 2))

    def test_body_timeout_is_distinct_and_does_not_leak_payload(self):
        import io
        import os
        from contextlib import redirect_stdout
        from unittest.mock import patch

        class Interrupted(io.BytesIO):
            def read(self, *args):
                raise TimeoutError("test-private-body")

        opener = Mock(side_effect=[TimeoutError("test-private-request"), Interrupted(),
                                   io.BytesIO(b'{"resultCode":"00","pageNo":1,"totalCount":0,"items":{"item":[]}}')])
        client = OpenDataClient("test-private-key", status_page_size=7500, opener=opener,
                                network_retry_timeout=60, sleeper=lambda _: None)
        log = io.StringIO()
        with patch.dict(os.environ, {"EV_COMPARE_INPUT": "true"}), redirect_stdout(log):
            batch = client.fetch_all("getChargerStatus", period=7)
        self.assertEqual((batch.pages, client.budget.used, client.budget.retries), (1, 3, 2))
        self.assertIn("stage request", log.getvalue())
        self.assertIn("stage body", log.getvalue())
        self.assertNotIn("test-private", log.getvalue())

    def test_inventory_probe_preserves_read_retries_and_never_rotates_status(self):
        import io
        from unittest.mock import patch
        from server.client import _StatusConnection

        reads = []
        def response(handler, request):
            conn = _StatusConnection("example.invalid", timeout=request.timeout)
            conn.connect()
            reads.append(conn.sock.settimeout.call_args.args[0])
            if len(reads) < 3:
                raise TimeoutError("slow response")
            result = io.BytesIO(b'{"resultCode":"00","pageNo":1,"totalCount":0,"items":{"item":[]}}')
            result.msg = "OK"
            result.code = 200
            result.info = lambda: {}
            return result

        def connected(conn):
            self.assertEqual(conn.timeout, 8)
            conn.sock = Mock()

        client = OpenDataClient("test", status_page_size=7500,
                                network_retry_timeout=60, sleeper=lambda _: None)
        with patch("server.client.API_BASE", "https://example.invalid"), \
                patch("server.client._StatusHTTPSHandler.https_open", response), \
                patch("http.client.HTTPSConnection.connect", connected), \
                patch("socket.create_connection", side_effect=AssertionError("unexpected network")):
            self.assertEqual(client.fetch_all("getChargerInfo").total_count, 0)
        self.assertEqual(reads, [30, 60, 60])
        self.assertEqual(client.connect_timeouts, [])
        self.assertEqual((client.budget.used, client.budget.retries), (3, 2))
