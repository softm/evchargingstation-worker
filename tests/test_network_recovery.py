import unittest
from unittest.mock import Mock
from urllib.error import HTTPError

from server.client import OpenDataClient, CollectionError


class CollectionRecovery(unittest.TestCase):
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
        self.assertEqual([c.kwargs["timeout"] for c in opener.call_args_list],[20,30,30])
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
