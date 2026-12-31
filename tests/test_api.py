"""Behavioral tests use local fixtures only; no live service key is required."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import traceback
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

from server.client import Batch, CallBudget, CollectionError, OpenDataClient, atomic_json, iso, parse_response, read_json
from server.collector import Collector, coordinates, normalize_station, timestamp
from server.http_server import Runtime, make_server


ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self):
        self.now = datetime(2026, 10, 19, 0, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


def row(station="TEST001", charger="02", **overrides):
    # These are test-only records, never shipped as collected or live data.
    return {
        "statNm": "테스트 전용 충전소", "statId": station, "chgerId": charger,
        "chgerType": "10", "stat": "2", "statUpdDt": "20200101120000",
        "addr": "테스트 주소", "addrDetail": "지하 주차장", "location": "입구 옆",
        "lat": "37.5665", "lng": "126.9780", "busiId": "TEST", "busiNm": "시험 운영기관",
        "zcode": "11", "zscode": "11110", "output": "100.5", "method": "단독",
        "useTime": "24시간 이용가능", "parkingFree": "", "limitYn": "", "delYn": "N",
        **overrides,
    }


def payload(items, total=None, page=1):
    return json.dumps({"resultCode": "00", "pageNo": page, "numOfRows": 10, "totalCount": len(items) if total is None else total, "items": {"item": items}}).encode()


class QueueOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return io.BytesIO(response)


class FakeClient:
    page_size = 9999

    def __init__(self, clock):
        self.clock = clock
        self.budget = CallBudget(per_run=100, per_day=1000, clock=clock)
        self.queue = []
        self.operations = []

    def add(self, items=None, error=None):
        self.queue.append(error if error else items)

    def fetch_all(self, operation, **parameters):
        self.operations.append((operation, parameters))
        self.budget.consume()
        result = self.queue.pop(0)
        if isinstance(result, BaseException):
            raise result
        start = self.clock()
        observed = iso(start + timedelta(seconds=1))
        items = [{**item, "_observedAt": observed} for item in result]
        return Batch(items, start, start + timedelta(seconds=2), len(items), 1)


class ResponseTests(unittest.TestCase):
    def test_json_xml_and_single_item_forms(self):
        flat = parse_response(payload([row()]))
        self.assertEqual(flat.items[0]["chgerId"], "02")
        wrapped = {"response": {"header": {"resultCode": 0}, "body": {"pageNo": "1", "totalCount": "1", "items": {"item": row()}}}}
        self.assertEqual(parse_response(json.dumps(wrapped).encode()).total_count, 1)
        xml = b'<response><header><resultCode>00</resultCode><totalCount>1</totalCount><pageNo>1</pageNo></header><body><items><item><statId>A</statId><chgerId>02</chgerId><stat>6</stat></item></items></body></response>'
        self.assertEqual(parse_response(xml).items[0]["stat"], "6")

    def test_empty_delta_is_valid_but_malformed_response_is_not(self):
        for empty in (None, "", [], {}):
            value = {"resultCode": "00", "totalCount": 0, "items": empty}
            self.assertEqual(parse_response(json.dumps(value).encode()).items, [])
        for malformed in (b"", b"<broken", b"not json", b'[]', b'{"resultCode":"00"}'):
            with self.assertRaises(CollectionError):
                parse_response(malformed)

    def test_xml_error_is_safe_and_entities_are_rejected(self):
        sample_secret = "test-secret-that-must-not-be-echoed"
        error = f'<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>{sample_secret}</errMsg><returnReasonCode>30</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>'.encode()
        with self.assertRaises(CollectionError) as caught:
            parse_response(error)
        self.assertEqual(caught.exception.code, "30")
        self.assertNotIn(sample_secret, str(caught.exception))
        with self.assertRaises(CollectionError):
            parse_response(b'<!DOCTYPE response [<!ENTITY x "bad">]><response>&x;</response>')

    def test_json_gateway_error_is_safe_directly_and_over_http(self):
        sample_secret = "fixture-secret-never-log"
        payload_bytes = json.dumps({"OpenAPI_ServiceResponse": {"cmmMsgHeader": {
            "errMsg": "INVALID_REQUEST_PARAMETER_ERROR",
            "returnAuthMsg": sample_secret,
            "returnReasonCode": "10",
        }}}).encode()
        with self.assertRaises(CollectionError) as caught:
            parse_response(payload_bytes)
        self.assertEqual(caught.exception.code, "10")
        self.assertNotIn(sample_secret, str(caught.exception))

        body = io.BytesIO(payload_bytes)
        error = HTTPError(f"https://example.invalid/?serviceKey={sample_secret}", 400, sample_secret, {}, body)
        client = OpenDataClient(sample_secret, opener=QueueOpener([error]), retries=0)
        with self.assertRaises(CollectionError) as caught:
            client.fetch_all("getChargerInfo")
        self.assertEqual(caught.exception.code, "10")
        rendered = "".join(traceback.format_exception(caught.exception))
        self.assertNotIn(sample_secret, rendered)
        self.assertNotIn("example.invalid", rendered)
        self.assertTrue(body.closed)

    def test_http_forbidden_structured_errors_use_safe_provider_codes(self):
        sample_secret = "fixture-secret-never-log"
        for code in ("20", "30"):
            bodies = (
                f'<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>{sample_secret}</errMsg><returnReasonCode>{code}</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>'.encode(),
                json.dumps({"response": {"header": {"resultCode": code, "resultMsg": sample_secret}}}).encode(),
            )
            for payload_bytes in bodies:
                with self.subTest(code=code, format=payload_bytes[:1]):
                    body = io.BytesIO(payload_bytes)
                    error = HTTPError(f"https://example.invalid/?serviceKey={sample_secret}", 403, sample_secret, {}, body)
                    client = OpenDataClient(sample_secret, opener=QueueOpener([error]), retries=0)
                    with self.assertRaises(CollectionError) as caught:
                        client.fetch_all("getChargerInfo")
                    self.assertEqual(caught.exception.code, code)
                    self.assertFalse(caught.exception.retryable)
                    rendered = "".join(traceback.format_exception(caught.exception))
                    self.assertNotIn(sample_secret, rendered)
                    self.assertNotIn("example.invalid", rendered)
                    self.assertTrue(body.closed)

    def test_http_forbidden_unstructured_or_success_body_stays_masked(self):
        sample_secret = "fixture-secret-never-log"
        bodies = (
            f"<html><body>Forbidden {sample_secret}</body></html>".encode(),
            sample_secret.encode(),
            json.dumps({"resultCode": sample_secret, "resultMsg": sample_secret}).encode(),
            payload([]),
        )
        for payload_bytes in bodies:
            with self.subTest(body=payload_bytes[:1]):
                body = io.BytesIO(payload_bytes)
                error = HTTPError(f"https://example.invalid/?serviceKey={sample_secret}", 403, sample_secret, {}, body)
                client = OpenDataClient(sample_secret, opener=QueueOpener([error]), retries=0)
                with self.assertRaises(CollectionError) as caught:
                    client.fetch_all("getChargerInfo")
                self.assertEqual(caught.exception.code, "HTTP_ERROR")
                self.assertIn("HTTP 403", caught.exception.message)
                rendered = "".join(traceback.format_exception(caught.exception))
                self.assertNotIn(sample_secret, rendered)
                self.assertNotIn("example.invalid", rendered)
                self.assertTrue(body.closed)

    def test_http_error_diagnostics_reject_oversized_bodies(self):
        body = io.BytesIO(b'{"resultCode":"20"}' + b" " * (64 * 1024))
        read = body.read
        requested_sizes = []

        def bounded_read(size=-1):
            self.assertGreater(size, 0)
            self.assertLessEqual(size, 64 * 1024 + 1)
            requested_sizes.append(size)
            return read(size)

        error = HTTPError("https://example.invalid/", 403, "Forbidden", {}, body)
        client = OpenDataClient("dummy", opener=QueueOpener([error]), retries=0)
        with patch.object(body, "read", side_effect=bounded_read):
            with self.assertRaises(CollectionError) as caught:
                client.fetch_all("getChargerInfo")
        self.assertEqual(caught.exception.code, "HTTP_ERROR")
        self.assertTrue(requested_sizes)
        self.assertTrue(body.closed)

    def test_encoded_key_is_encoded_once_and_all_pages_are_fetched(self):
        opener = QueueOpener([payload([row(charger=f"{i:02}") for i in range(10)], total=11), payload([row(charger="10")], total=11, page=2)])
        client = OpenDataClient("dummy%2Bkey%2F%3D", page_size=10, opener=opener, retries=0)
        batch = client.fetch_all("getChargerInfo")
        self.assertEqual(len(batch.items), 11)
        self.assertEqual(batch.pages, 2)
        query = parse_qs(urlsplit(opener.requests[0].full_url).query)
        self.assertEqual(query["serviceKey"], ["dummy+key/="])
        self.assertEqual(query["dataType"], ["JSON"])
        self.assertNotIn("zcode", query)
        self.assertTrue(opener.requests[0].full_url.startswith("https://apis.data.go.kr/"))

    def test_incomplete_and_unstable_inventory_pages_fail(self):
        cases = [
            [payload([row()], total=11)],
            [payload([row(charger=str(i)) for i in range(10)], total=11), payload([row()], total=12, page=2)],
        ]
        for responses in cases:
            client = OpenDataClient("dummy", page_size=10, opener=QueueOpener(responses), retries=0)
            with self.assertRaises(CollectionError):
                client.fetch_all("getChargerInfo")

    def test_relative_status_window_can_change_page_count(self):
        opener = QueueOpener([
            payload([row(charger=str(i)) for i in range(10)], total=11),
            payload([row(charger="10"), row(charger="11")], total=12, page=2),
        ])
        client = OpenDataClient("dummy", page_size=10, opener=opener, retries=0)
        result = client.fetch_all("getChargerStatus", period=10)
        self.assertEqual(len(result.items), 12)
        self.assertEqual(result.pages, 2)


class ParallelInventoryTests(unittest.TestCase):
    def test_parallel_full_pages_are_complete_and_budget_is_atomic(self):
        class PagedOpener:
            def __init__(self):
                self.seen = []

            def __call__(self, request, timeout):
                number = int(parse_qs(urlsplit(request.full_url).query)["pageNo"][0])
                self.seen.append(number)
                start = (number - 1) * 10
                items = [row(station=f"PARALLEL{i:03d}") for i in range(start, min(start + 10, 23))]
                return io.BytesIO(payload(items, total=23, page=number))
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "api-budget.json"
            opener = PagedOpener()
            budget = CallBudget(per_run=10, per_day=10, ledger=ledger, clock=Clock())
            client = OpenDataClient("TESTKEY", opener=opener, page_size=10,
                                    inventory_workers=3, budget=budget, clock=Clock())
            batch = client.fetch_all("getChargerInfo")
            self.assertEqual(batch.pages, 3)
            self.assertEqual(len(batch.items), 23)
            self.assertEqual({item["statId"] for item in batch.items}, {f"PARALLEL{i:03d}" for i in range(23)})
            self.assertEqual(set(opener.seen), {1, 2, 3})
            self.assertEqual(budget.used, 3)
            self.assertEqual(read_json(ledger)["calls"], 3)

    def test_parallel_inventory_rejects_inconsistent_later_page(self):
        def opener(request, timeout):
            number = int(parse_qs(urlsplit(request.full_url).query)["pageNo"][0])
            count = 21 if number == 2 else 20
            return io.BytesIO(payload([row(station=f"P{number}-{i}") for i in range(10)], total=count, page=number))
        client = OpenDataClient("TESTKEY", opener=opener, page_size=10, inventory_workers=2)
        with self.assertRaises(CollectionError) as caught:
            client.fetch_all("getChargerInfo")
        self.assertEqual(caught.exception.code, "INCONSISTENT_PAGES")


class BudgetTests(unittest.TestCase):
    def test_bad_ledger_does_not_reset_or_make_a_request(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "budget.json"
            for raw in ["{", "null", "{}", '{"date":"2026-10-19","calls":false}',
                        '{"date":"2026-10-20","calls":100}', '{"date":"2026-10-19","calls":-1}']:
                ledger.write_text(raw)
                budget = CallBudget(ledger=ledger, clock=Clock())
                opener = QueueOpener([])
                with self.assertRaisesRegex(CollectionError, 'INVALID_LEDGER'):
                    OpenDataClient("dummy", budget=budget, opener=opener).fetch_all("getChargerInfo")
                self.assertEqual((ledger.read_text(), opener.requests, budget.used), (raw, [], 0))

    def test_missing_or_regressing_ledger_in_same_run(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "budget.json"
            budget = CallBudget(ledger=ledger, clock=Clock())
            budget.consume()
            ledger.unlink()
            with self.assertRaisesRegex(CollectionError, 'INVALID_LEDGER'):
                budget.consume()
            atomic_json(ledger, {"date": "2026-10-19", "calls": 0})
            with self.assertRaisesRegex(CollectionError, 'INVALID_LEDGER'):
                budget.consume()

    def test_attempts_separate_initial_requests_and_retries(self):
        opener = QueueOpener([TimeoutError(), payload([row()]), payload([])])
        client = OpenDataClient("dummy", opener=opener, sleeper=lambda _: None)
        client.fetch_all("getChargerInfo")
        client.fetch_all("getChargerStatus", period=2)
        self.assertEqual(client.budget.attempts, {"getChargerInfo": 2, "getChargerStatus": 1})
        self.assertEqual((client.budget.used, client.budget.retries), (3, 1))
        client.budget.reset_run()
        self.assertEqual((client.budget.attempts, client.budget.retries), ({}, 0))

    def test_run_and_persisted_daily_limits_include_failed_attempts(self):
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "budget.json"
            budget = CallBudget(per_run=1, per_day=2, ledger=ledger, clock=clock)
            client = OpenDataClient("dummy", budget=budget, opener=QueueOpener([TimeoutError()]), retries=0)
            with self.assertRaises(CollectionError):
                client.fetch_all("getChargerInfo")
            self.assertEqual(budget.used, 1)
            with self.assertRaises(CollectionError) as caught:
                budget.consume()
            self.assertEqual(caught.exception.code, "RUN_BUDGET_EXCEEDED")
            second = CallBudget(per_run=10, per_day=2, ledger=ledger, clock=clock)
            second.consume()
            with self.assertRaises(CollectionError) as caught:
                second.consume()
            self.assertEqual(caught.exception.code, "DAILY_BUDGET_EXCEEDED")
            clock.advance(24 * 3600)
            second.consume()
            self.assertEqual(read_json(ledger)["calls"], 1)


class NormalizationTests(unittest.TestCase):
    def test_unknown_booleans_connector_and_old_change_time_are_preserved(self):
        source = row(_observedAt="2026-10-19T00:00:00Z", stat="6")
        station = normalize_station("TEST001", [source])
        self.assertIsNone(station["parkingFree"])
        self.assertIsNone(station["restricted"])
        charger = station["chargers"][0]
        self.assertEqual(charger["id"], "02")
        self.assertEqual(charger["type"], "10")
        self.assertEqual(charger["status"], "6")
        self.assertEqual(charger["outputKw"], 100.5)
        self.assertEqual(charger["statusChangedAt"], "2020-01-01T03:00:00Z")
        self.assertEqual(charger["observedAt"], "2026-10-19T00:00:00Z")

    def test_all_published_facility_and_charger_fields_survive_normalization(self):
        first = row(
            kind="A0", kindDetail="A001", trafficYn="Y",
            floorNum="B2", floorType="B", maker="충전기제조사",
            year="2024", powerType="DC", location="지하 2층 동쪽", addrDetail="A구역",
        )
        second = row(
            charger="03", kind="A0", kindDetail="A001", trafficYn="Y",
            floorNum="B3", floorType="B", maker="다른제조사",
            year="2025", powerType="AC", location="지하 3층 서쪽", addrDetail="B구역",
        )
        station = normalize_station("TEST001", [first, second])
        self.assertEqual(station["facilityKind"], "A0")
        self.assertEqual(station["facilityDetailCode"], "A001")
        self.assertTrue(station["convenienceProvided"])
        self.assertIn("B2", station["floorNumbers"])
        self.assertIn("B3", station["floorNumbers"])
        self.assertEqual(station["floorTypes"], "B")
        charger = station["chargers"][0]
        self.assertEqual(charger["manufacturer"], "충전기제조사")
        self.assertEqual(charger["installationYear"], "2024")
        self.assertEqual(charger["floorNumber"], "B2")
        self.assertEqual(charger["floorType"], "B")
        self.assertEqual(charger["powerType"], "DC")
        self.assertEqual(charger["location"], "지하 2층 동쪽")
        self.assertEqual(charger["detailAddress"], "A구역")
        self.assertEqual(station["chargers"][1]["location"], "지하 3층 서쪽")
        self.assertEqual(station["chargers"][1]["detailAddress"], "B구역")
        empty = normalize_station("UNKNOWN", [row()])
        self.assertIsNone(empty["convenienceProvided"])
        self.assertEqual(empty["chargers"][0]["manufacturer"], "")

    def test_unknown_new_codes_and_invalid_coordinates_do_not_become_available(self):
        station = normalize_station("A", [row(stat="77", chgerType="11", output="50+50", lat="0", lng="0")])
        self.assertEqual(station["chargers"][0]["status"], "77")
        self.assertEqual(station["chargers"][0]["type"], "11")
        self.assertIsNone(station["chargers"][0]["outputKw"])
        self.assertEqual((station["lat"], station["lng"]), (None, None))
        self.assertEqual(coordinates(row(lat="NaN")), (None, None))
        self.assertIsNone(timestamp("20260230120000"))


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.clock = Clock()
        self.client = FakeClient(self.clock)
        self.collector = Collector(self.client, output_dir=self.directory / "public-data", state_dir=self.directory / "private", clock=self.clock)

    def tearDown(self):
        self.temporary.cleanup()

    def manifest(self):
        return read_json(self.collector.output_dir / "manifest.json")

    def region(self, code="11"):
        path = next(region["path"] for region in self.manifest()["regions"] if region["code"] == code)
        return read_json(self.collector.output_dir / path)

    def full(self, rows=None):
        self.client.add(rows if rows is not None else [row()])
        return self.collector.run("full")

    def test_full_national_snapshot_is_sharded_and_deleted_chargers_are_removed(self):
        self.full([row(), row(charger="03", delYn="Y"), row(station="OTHER", zcode="99", lat="35.1")])
        manifest = self.manifest()
        self.assertEqual(manifest["totalStations"], 2)
        self.assertEqual(manifest["totalChargers"], 2)
        self.assertEqual(manifest["dataCompleteness"]["station"]["coordinates"], 2)
        self.assertEqual(manifest["dataCompleteness"]["charger"]["manufacturer"], 0)
        self.assertEqual(manifest["dataCompleteness"]["station"]["facilityKind"], 0)
        self.assertEqual({region["code"] for region in manifest["regions"]}, {"11", "99"})
        self.assertEqual(self.client.operations[0], ("getChargerInfo", {}))
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["id"], "02")
        self.assertTrue(all((self.collector.output_dir / region["path"]).is_file() for region in manifest["regions"]))
        self.assertEqual(manifest["statusCoverageAt"], "2026-10-19T00:00:00Z")
        self.assertEqual(manifest["inventoryUpdatedAt"], "2026-10-19T00:00:02Z")

    def test_inventory_audit_counts_raw_fields_without_publishing_or_replacing_them(self):
        result = self.full([
            row(charger="01", limitYn="Y"), row(charger="02", limitYn="N", stat="9", statUpdDt=" "),
            row(charger="03", stat="9", statUpdDt="20260230120000", delYn=""),
            row(charger="04", statUpdDt="private-value", limitYn="N"),
            row(charger="05", delYn="Y", statUpdDt=None, limitYn="Y"),
        ])
        self.assertEqual(result["inventoryAudit"], {
            "pageSize": 9999, "totalCount": 5, "received": 5, "deleted": 1,
            "unknownDeletion": 1, "retained": 4, "restrictedChargers": 1,
            "unknownRestriction": 1, "missingStatUpdDt": 1, "invalidStatUpdDt": 2,
            "unusableTimeWithStatus9": 2,
        })
        self.assertNotIn("private-value", json.dumps(result))
        self.assertNotIn("inventoryAudit", self.manifest())
        self.assertEqual(result["calls"], 1)
        station = self.region()["stations"][0]
        self.assertTrue(station["restricted"])
        self.assertEqual(len(station["chargers"]), 4)
        for charger in station["chargers"][1:]:
            self.assertIsNone(charger["statusChangedAt"])
            self.assertIsNotNone(charger["observedAt"])
        self.client.add([])
        self.assertNotIn("inventoryAudit", self.collector.run("status"))

    def test_inventory_audit_preserves_missing_time_before_valid_catch_up(self):
        self.collector.adaptive_period = True
        self.client.add([row(stat="9", statUpdDt=None)])
        self.client.add([row(stat="2", statUpdDt="20261019090001")])
        result = self.collector.run("full")
        self.assertEqual(result["catchUp"], "ok")
        self.assertEqual(result["inventoryAudit"]["missingStatUpdDt"], 1)
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["statusChangedAt"], "2026-10-19T00:00:01Z")

    def slow_inventory(self, delta):
        fetch = self.client.fetch_all
        def delayed(operation, **kwargs):
            batch = fetch(operation, **kwargs)
            if operation == "getChargerInfo":
                self.clock.advance(240)
                return Batch(batch.items, batch.started_at, self.clock(), batch.total_count, batch.pages)
            return batch
        self.client.fetch_all = delayed
        self.client.add([row()])
        self.client.add(delta)
        return self.collector.run("auto")

    def test_cron_owner_skips_overlapping_actions_status_requests(self):
        self.collector.catch_up_enabled = False
        result = self.slow_inventory([row(stat="3")])
        self.assertEqual((result["catchUp"], result["calls"]), (None, 1))
        self.assertEqual(self.client.operations, [("getChargerInfo", {})])
        self.assertEqual(self.manifest()["statusCoverageAt"], "2026-10-19T00:00:00Z")

    def test_full_catches_up_changes_before_publishing(self):
        result = self.slow_inventory([row(stat="3", statUpdDt="20261019090300")])
        self.assertEqual((result["catchUp"], result["calls"]), ("ok", 2))
        self.assertEqual((result["inventoryPages"], result["statusPages"], result["pages"]), (1, 1, 2))
        self.assertEqual(self.manifest()["statusCoverageAt"], "2026-10-19T00:04:00Z")
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")

    def test_failed_catchup_keeps_verified_inventory_time_and_rows(self):
        result = self.slow_inventory([row(stat="3"), row(stat="")])
        self.assertEqual(result["catchUp"], "INVALID_STATUS")
        self.assertEqual(self.manifest()["statusCoverageAt"], "2026-10-19T00:00:00Z")
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "2")

    def test_empty_delta_preserves_station_and_advances_only_coverage(self):
        self.full()
        old_changed = self.region()["stations"][0]["chargers"][0]["statusChangedAt"]
        self.clock.advance(300)
        self.client.add([])
        result = self.collector.run("status")
        self.assertEqual(result["operation"], "status")
        self.assertEqual(self.manifest()["totalChargers"], 1)
        self.assertEqual(self.manifest()["statusCoverageAt"], "2026-10-19T00:05:00Z")
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["statusChangedAt"], old_changed)

    def test_actions_budget_recovers_after_timeouts_without_resetting_usage(self):
        # Reproduce 987 calls spent and 54 inventory pages, using small fixtures.
        import re
        def daily_limit(name):
            workflow = (ROOT / ".github/workflows" / name).read_text()
            match = re.search(r"MAX_API_CALLS_PER_DAY: \$\{\{ vars\.MAX_API_CALLS_PER_DAY \|\| '(\d+)'", workflow)
            self.assertIsNotNone(match)
            return int(match.group(1))
        limit = daily_limit("collect-and-deploy.yml")
        self.assertEqual(limit, daily_limit("status-rollout.yml"))
        self.assertGreaterEqual(limit, 288 * 100)
        rows = [row(station=f"EV{i:05d}") for i in range(532)]
        self.full(rows)
        self.clock.advance(601)
        ledger = self.directory / "budget.json"
        atomic_json(ledger, {"date": "2026-10-19", "calls": 987})
        pages = [payload(rows[i:i+10], len(rows), i//10+1) for i in range(0, len(rows), 10)]
        opener = QueueOpener([TimeoutError(), *pages, payload([])])
        def set_budget(day):
            self.collector.client = OpenDataClient(
                "dummy", budget=CallBudget(per_day=day, ledger=ledger, clock=self.clock),
                opener=opener, page_size=10, clock=self.clock, sleeper=lambda _: None)
        set_budget(1000)
        with self.assertRaisesRegex(CollectionError, "DAILY_BUDGET_EXCEEDED"):
            self.collector.run("auto")
        self.assertEqual(opener.requests, [])
        set_budget(limit)
        self.collector.adaptive_period = True
        result = self.collector.run("auto")
        self.assertEqual((result["inventoryPages"], result["catchUp"]), (54, "ok"))
        self.assertEqual(result["inventoryAudit"]["pageSize"], 10)
        self.assertEqual(result["inventoryAudit"]["received"], len(rows))
        self.assertEqual(read_json(ledger)["calls"], 987 + 1 + 54 + 1)
        self.assertEqual(self.manifest()["totalChargers"], len(rows))

    def test_repeated_expired_recovery_costs_zero_until_kst_reset(self):
        self.clock.now = datetime(2026, 12, 28, 14, 40, tzinfo=timezone.utc)
        rows = [row(station=f"ST{i:03d}") for i in range(11)]
        self.full(rows)
        self.clock.advance(601)
        ledger = self.directory / "budget.json"
        atomic_json(ledger, {"date": "2026-12-28", "calls": 999})
        budget = CallBudget(ledger=ledger, clock=self.clock)
        opener = QueueOpener([payload(rows[:10], 11), payload(rows[10:], 11, 2)])
        self.collector.client = OpenDataClient("dummy", budget=budget, opener=opener,
                                              page_size=10, clock=self.clock)
        old_state = self.collector.state_path.read_bytes()
        old_manifest = self.manifest()
        for _ in range(2):
            with self.assertRaises(CollectionError) as failure:
                self.collector.run("auto")
            self.assertEqual(failure.exception.code, "DAILY_BUDGET_EXCEEDED")
            self.assertEqual((budget.used, opener.requests), (0, []))
            self.assertEqual(read_json(ledger)["calls"], 999)
            self.assertEqual(self.collector.state_path.read_bytes(), old_state)
            self.assertEqual(self.manifest(), old_manifest)
        self.clock.advance(600)
        result = self.collector.run("auto")
        self.assertEqual((result["operation"], result["calls"]), ("full", 2))
        self.assertEqual(read_json(ledger), {"date": "2026-12-29", "calls": 2})

    def test_recovery_preflight_charges_only_the_triggering_delta(self):
        self.full([row(station=f"ST{i:03d}") for i in range(11)])
        self.clock.advance(301)
        self.client.page_size = 10
        self.client.budget = CallBudget(per_day=2, clock=self.clock)
        self.client.add([row(station="NEW")])
        before = self.manifest()
        with self.assertRaises(CollectionError) as failure:
            self.collector.run("auto")
        self.assertEqual(failure.exception.code, "DAILY_BUDGET_EXCEEDED")
        self.assertEqual(self.client.budget.used, 1)
        self.assertEqual(self.client.operations[-1][0], "getChargerStatus")
        self.assertEqual(self.manifest(), before)
        self.assertTrue(read_json(self.collector.state_path)["needsFullRefresh"])

    def test_inconsistent_inventory_retry_starts_over_and_keeps_ledger(self):
        self.full()
        self.clock.advance(601)
        before = self.manifest()
        rows = [row(station=f"NEW{i}") for i in range(11)]
        ledger = self.directory / "budget.json"
        atomic_json(ledger, {"date": "2026-10-19", "calls": 664})
        opener = QueueOpener([payload([row(station=f"OLD{i}") for i in range(10)], 11),
                              payload(rows[10:], 12, 2),
                              payload(rows[:10], 11), payload(rows[10:], 11, 2)])
        def new_client():
            return OpenDataClient("dummy", budget=CallBudget(ledger=ledger, clock=self.clock),
                                  opener=opener, page_size=10, inventory_workers=3, clock=self.clock)
        self.collector.client = new_client()
        with self.assertRaises(CollectionError) as caught:
            self.collector.run("auto")
        self.assertEqual(caught.exception.code, "INCONSISTENT_PAGES")
        self.assertEqual(self.manifest(), before)
        self.assertTrue(read_json(self.collector.state_path)["needsFullRefresh"])
        self.assertEqual(read_json(ledger)["calls"], 666)
        self.clock.advance(300)
        self.collector.client = new_client()
        self.assertEqual(self.collector.run("auto")["operation"], "full")
        self.assertEqual([parse_qs(urlsplit(r.full_url).query)["pageNo"][0]
                          for r in opener.requests], ["1", "2", "1", "2"])
        self.assertEqual(read_json(ledger)["calls"], 668)
        self.assertEqual({s["id"] for s in self.region()["stations"]}, {r["statId"] for r in rows})

    def test_gap_over_ten_minutes_recovers_from_full_inventory(self):
        self.full()
        self.clock.advance(601)
        self.client.add([row(stat="3")])
        result = self.collector.run("auto")
        self.assertEqual(result["operation"], "full")
        self.assertEqual(self.client.operations[-1][0], "getChargerInfo")

    def slow_status_recovery(self, replacement):
        self.full()
        self.clock.advance(540)
        self.client.add([])
        self.client.add([replacement])
        fetch_all = self.client.fetch_all

        def delayed_fetch(operation, **parameters):
            batch = fetch_all(operation, **parameters)
            if operation == "getChargerStatus":
                self.clock.advance(120)
                return Batch(batch.items, batch.started_at, self.clock(), batch.total_count, batch.pages)
            return batch

        with patch.object(self.client, "fetch_all", side_effect=delayed_fetch):
            result = self.collector.run("status")

        self.assertEqual(result["operation"], "full-recovery")
        self.assertEqual(self.client.operations[-1][0], "getChargerInfo")

    def test_slow_status_pages_must_overlap_the_previous_confirmation(self):
        self.slow_status_recovery(row(stat="3", statUpdDt="20261019091000"))
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")

    def test_slow_status_recovery_does_not_make_tied_status_public(self):
        self.slow_status_recovery(row(stat="3"))
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "0")
        private = next(iter(read_json(self.collector.state_path)["rows"].values()))
        self.assertEqual(private["stat"], "3")
        self.assertEqual(self.manifest()["statusConflicts"], 1)

    def test_malformed_status_does_not_renew_previous_available_charger(self):
        malformed = (
            {"statId": "TEST001", "chgerId": "02", "statUpdDt": "20261019090400"},
            {"statId": "TEST001", "chgerId": "02", "stat": "3"},
            {"statId": "TEST001", "chgerId": "02", "stat": "3", "statUpdDt": "invalid"},
        )
        for incoming in malformed:
            with self.subTest(incoming=incoming):
                self.full([row(stat="2", statUpdDt="20261019085900")])
                before = (self.collector.output_dir / "manifest.json").read_bytes()
                self.clock.advance(300)
                self.client.add([incoming])
                with self.assertRaises(CollectionError) as caught:
                    self.collector.run("status")
                self.assertEqual(caught.exception.code, "INVALID_STATUS")
                self.assertEqual((self.collector.output_dir / "manifest.json").read_bytes(), before)
                self.assertTrue(read_json(self.collector.state_path)["needsFullRefresh"])

    def test_transport_only_retry_preserves_checkpoint_within_ten_minutes(self):
        self.full()
        self.collector.adaptive_period = True
        before = self.manifest()
        self.clock.advance(310)
        self.client.add(error=CollectionError("NETWORK_ERROR", "transport"))
        with self.assertRaises(CollectionError):
            self.collector.run("auto")
        self.assertEqual(self.manifest(), before)
        self.assertFalse(read_json(self.collector.state_path)["needsFullRefresh"])
        self.clock.advance(177)
        self.client.add([row(stat="3")])
        self.assertEqual(self.collector.run("auto")["operation"],"status")
        self.assertEqual(self.client.operations[-1], ("getChargerStatus", {"period":10}))

    def test_network_error_does_not_allow_overdue_status_only_run(self):
        self.full()
        self.clock.advance(310)
        self.client.add(error=CollectionError("NETWORK_ERROR", "transport"))
        with self.assertRaises(CollectionError):
            self.collector.run("auto")
        self.clock.advance(291)
        self.client.add([row()])
        self.assertEqual(self.collector.run("auto")["operation"], "full")

    def test_recovery_inventory_error_keeps_force_refresh(self):
        self.full()
        self.clock.advance(310)
        self.client.add([row(station="NEW")])
        self.client.add(error=CollectionError("NETWORK_ERROR", "transport"))
        with self.assertRaises(CollectionError):
            self.collector.run("auto")
        self.assertTrue(read_json(self.collector.state_path)["needsFullRefresh"])

    def test_fast_inventory_provides_real_delta_when_comparing(self):
        self.collector.adaptive_period = True
        self.client.add([row()])
        self.client.add([row(stat="3")])
        result = self.collector.run("auto")
        self.assertEqual((result["operation"],result["catchUp"]), ("full","ok"))
        self.assertEqual(self.client.operations[-1], ("getChargerStatus", {"period":2}))

    def test_failed_run_keeps_manifest_and_marks_recovery_needed(self):
        self.full()
        before = (self.collector.output_dir / "manifest.json").read_bytes()
        self.clock.advance(300)
        self.client.add(error=CollectionError("INCOMPLETE_PAGE", "test fixture error"))
        with self.assertRaises(CollectionError):
            self.collector.run("status")
        self.assertEqual((self.collector.output_dir / "manifest.json").read_bytes(), before)
        self.assertTrue(read_json(self.collector.state_path)["needsFullRefresh"])
        self.client.add([row()])
        self.assertEqual(self.collector.run("auto")["operation"], "full")

    def test_duplicates_and_all_deleted_inventory_do_not_replace_good_snapshot(self):
        self.full()
        before = (self.collector.output_dir / "manifest.json").read_bytes()
        for bad_rows in ([row(), row()], [row(delYn="Y")], []):
            self.client.add(bad_rows)
            with self.assertRaises(CollectionError):
                self.collector.run("full")
            self.assertEqual((self.collector.output_dir / "manifest.json").read_bytes(), before)

    def test_out_of_order_change_does_not_overwrite_newer_status(self):
        self.full([row(stat="3", statUpdDt="20261019085900")])
        self.clock.advance(300)
        self.client.add([row(stat="2", statUpdDt="20261019085000")])
        self.collector.run("status")
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")

    def test_equal_time_delta_is_private_until_newer_status(self):
        initial = row(stat="2", statUpdDt="20261019085910")
        tie = dict(initial, stat="3", nowTsdt="20261019085910")
        other = row(charger="03", statUpdDt="20261019085900")
        self.full([initial, other])
        for updates in ([tie, dict(other, stat="3", statUpdDt="20261019090400")],
                        [], [tie], [initial], [dict(initial, statUpdDt="20261019085000")]):
            self.clock.advance(300)
            self.client.add(updates)
            self.collector.run("status")
            first, second = self.region()["stations"][0]["chargers"]
            self.assertEqual((first["status"], second["status"]), ("0", "3"))
            self.assertIsNone(first["currentStartedAt"])
            self.assertNotIn("_statusConflict", first)
            self.assertEqual(self.manifest()["statusConflicts"], 1)
            self.assertNotIn("statusRegressions", self.manifest())
            if len(updates) == 2:
                private = read_json(self.collector.state_path)["rows"]
                self.assertEqual(next(r["stat"] for r in private.values() if r["chgerId"] == "02"), "3")
        self.clock.advance(300)
        self.client.add([dict(tie, statUpdDt="20261019092800")])
        self.collector.run("status")
        self.assertNotIn("statusConflicts", self.manifest())
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")

    def test_tie_survives_inventory_and_failed_batch(self):
        initial = row(stat="3", statUpdDt="20261019085910")
        tie = dict(initial, stat="2")
        self.full([initial])
        self.clock.advance(300)
        self.client.add([tie])
        self.collector.run("status")
        self.clock.advance(300)
        self.client.add([dict(tie, statUpdDt="20261019090900"), dict(tie, stat="")])
        with self.assertRaises(CollectionError):
            self.collector.run("status")
        for raw in [tie, dict(initial, statUpdDt="20261019085810"), initial]:
            self.full([raw])
            self.assertEqual(self.manifest()["statusConflicts"], 1)
            self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "0")
        self.full([dict(tie, statUpdDt="20261019090900")])
        self.assertNotIn("statusConflicts", self.manifest())
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "2")

    def test_conflict_does_not_move_to_replacement_or_deleted_charger(self):
        before = [row(charger=c, statUpdDt="20261019085910") for c in ("01","02","03")]
        self.full(before)
        self.clock.advance(300)
        self.client.add([dict(r, stat="3") for r in before])
        self.collector.run("status")
        self.assertEqual(self.manifest()["statusConflicts"], 3)
        self.clock.advance(300)
        self.client.add([dict(before[2], busiId="", statUpdDt="20261019090800")])
        self.collector.run("status")
        self.assertEqual(self.manifest()["statusConflicts"], 3)
        self.full([dict(before[0], delYn="Y"), dict(before[1], busiId="OTHER"),
                   dict(before[2], statUpdDt="20261019090900")])
        self.assertNotIn("statusConflicts", self.manifest())
        self.assertEqual([(r["id"],r["status"]) for r in self.region()["stations"][0]["chargers"]],
                         [("02","2"), ("03","2")])

    def test_full_recovery_cannot_refresh_a_regressed_status(self):
        old = row(stat="2", statUpdDt="20261019085910", nowTsdt="")
        self.full([old])
        observed = self.region()["stations"][0]["chargers"][0]["observedAt"]
        self.clock.advance(1323)
        late = row(stat="3", statUpdDt="20261019083250", nowTsdt="20261019083000", addr="new")
        self.client.add([late])
        self.collector.run("auto")
        def check_hold():
            self.assertEqual(self.manifest()["statusRegressions"], 1)
            station = self.region()["stations"][0]
            self.assertEqual(station["address"], "new")
            current = station["chargers"][0]
            self.assertEqual(current["status"], "0")
            self.assertEqual(current["observedAt"], observed)
            self.assertEqual(current["statusChangedAt"], timestamp(old["statUpdDt"]))
            self.assertIsNone(current["currentStartedAt"])
            private = next(iter(read_json(self.collector.state_path)["rows"].values()))
            self.assertEqual(private["stat"], "2")
        check_hold()
        for updates in ([], [late], [dict(old, busiId="")]):
            self.clock.advance(300)
            self.client.add(updates)
            self.collector.run("status")
            check_hold()
        self.clock.advance(300)
        self.client.add([dict(old, statUpdDt="20261019093700", stat="3")])
        self.collector.run("status")
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")
        self.assertNotIn("statusRegressions", self.manifest())

    def test_repeat_inventory_cannot_drop_hold_without_source_evidence(self):
        before = row(statUpdDt="20261019085910", stat="3", nowTsdt="20261019085800")
        self.full([before])
        for change in (dict(statUpdDt="20261019083250"), dict(statUpdDt=""),
                       dict(statUpdDt="bad"), dict(stat=""), dict(busiId=""),
                       dict(statUpdDt="20261019083250")):
            self.clock.advance(300)
            self.full([dict(before, addr="new", **change)])
            station = self.region()["stations"][0]
            self.assertEqual(station["address"], "new")
            self.assertEqual(station["chargers"][0]["status"], "0")
            self.assertIsNone(station["chargers"][0]["currentStartedAt"])
            self.assertEqual(self.manifest()["statusRegressions"], 1)
        self.full([before])
        self.assertNotIn("statusRegressions", self.manifest())
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")

    def test_held_inventory_missing_owner_requires_original_operator_in_delta(self):
        before = row(statUpdDt="20261019085910")
        self.full([dict(before, _statusConflict=True, _statusRegressed=True, _regressionOwner="OTHER")])
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "2")
        self.full([dict(before, statUpdDt="20261019085000")])
        self.full([dict(before, busiId="", statUpdDt="20261019090000")])
        self.assertEqual(self.manifest()["statusRegressions"], 1)
        self.assertEqual(self.region()["stations"][0]["operatorId"], "")
        self.clock.advance(300)
        self.client.add([dict(before, stat="3", statUpdDt="20261019090100")])
        self.collector.run("status")
        self.assertNotIn("statusRegressions", self.manifest())
        self.assertEqual(self.region()["stations"][0]["chargers"][0]["status"], "3")
        private = next(iter(read_json(self.collector.state_path)["rows"].values()))
        self.assertNotIn("_regressionOwner", private)

    def test_inventory_tie_with_prior_or_held_timestamp_needs_newer_source(self):
        before = [row(charger=c, statUpdDt="20261019085910") for c in ("01", "02", "03")]
        self.full(before)
        self.full([before[0], dict(before[1], statUpdDt="20261019085000"), before[2]])
        self.full([dict(r, stat="3", busiId="OTHER" if r is before[2] else "TEST") for r in before])
        self.assertEqual(self.manifest()["statusConflicts"], 2)
        self.assertEqual([r["status"] for r in self.region()["stations"][0]["chargers"]], ["0","0","3"])
        self.full([before[0], dict(before[1], statUpdDt="20261019090000")])
        self.assertEqual(self.manifest()["statusConflicts"], 1)
        self.assertEqual([r["status"] for r in self.region()["stations"][0]["chargers"]], ["0","2"])

    def test_full_refresh_respects_operator_deletion_and_real_catchup(self):
        self.full([row(charger=c, statUpdDt="20261019085900") for c in ("01","02","03")])
        self.clock.advance(300)
        self.collector.adaptive_period = True
        self.client.add([row(charger="01", delYn="Y"), row(charger="02", busiId="OTHER", stat="3"),
                         row(charger="03")])
        self.client.add([row(charger="03", stat="4", statUpdDt="20261019090500")])
        self.collector.run("full")
        chargers = self.region()["stations"][0]["chargers"]
        self.assertEqual([(c["id"],c["status"]) for c in chargers], [("02","3"), ("03","4")])
        self.assertNotIn("statusRegressions", self.manifest())

    def test_failed_inventory_keeps_delta_trigger_and_terminal_error_separate(self):
        from contextlib import redirect_stdout
        for reason in ("NEW_CHARGER", "STATUS_GAP", "ID_COLLISION"):
            with self.subTest(reason=reason):
                self.full()
                before = self.manifest()
                self.clock.advance(300)
                self.client.add(error=CollectionError(reason, "private delta"))
                self.client.add(error=CollectionError("NETWORK_ERROR", "private inventory"))
                log = io.StringIO()
                with patch.dict(os.environ, {"EV_COMPARE_INPUT": "true"}), redirect_stdout(log):
                    with self.assertRaises(CollectionError) as failure:
                        self.collector.run("auto")
                self.assertEqual(failure.exception.code, "NETWORK_ERROR")
                self.assertEqual(log.getvalue().strip(), "EV full recovery trigger " + reason)
                self.assertEqual(self.manifest(), before)
                self.assertEqual(self.client.budget.used, 2)
                self.assertTrue(read_json(self.collector.state_path)["needsFullRefresh"])

    def test_new_status_only_charger_triggers_real_full_recovery(self):
        self.full()
        self.clock.advance(300)
        self.client.add([row(station="NEW")])
        self.client.add([row(), row(station="NEW")])
        result = self.collector.run("status")
        self.assertEqual(result["operation"], "full-recovery")
        self.assertEqual(self.manifest()["totalStations"], 2)


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        public = self.directory / "public"
        public.mkdir()
        (public / "index.html").write_text("<!doctype html><title>test</title>")
        (self.directory / "private-secret.txt").write_text("PRIVATE_TEST_CONTENT")
        self.runtime = Runtime(public_dir=public, data_dir=public / "data", state_dir=self.directory / "private", service_key="")
        self.server = make_server(self.runtime, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temporary.cleanup()

    def test_unconfigured_manifest_and_public_only_configuration(self):
        with urlopen(self.base + "/api/manifest.json") as response:
            manifest = json.load(response)
        self.assertEqual(manifest["mode"], "unconfigured")
        self.assertEqual(manifest["totalStations"], 0)
        with urlopen(self.base + "/config.js") as response:
            configuration = response.read().decode()
        self.assertIn('"apiBaseUrl": "/api"', configuration)
        self.assertNotIn("DATA_GO_KR_SERVICE_KEY", configuration)

    def test_private_paths_and_external_origins_are_not_served(self):
        for path in ("/../private-secret.txt", "/%2e%2e/private-secret.txt", "/.env", "/api/../private-secret.txt", "/api/releases/../../private-secret.txt"):
            with self.assertRaises(HTTPError) as caught:
                urlopen(self.base + path)
            self.assertEqual(caught.exception.code, 404)
        request = Request(self.base + "/api/manifest.json", headers={"Origin": "https://unapproved.example"})
        with self.assertRaises(HTTPError) as caught:
            urlopen(request)
        self.assertEqual(caught.exception.code, 403)

    def test_manifest_referenced_shard_and_current_region_alias(self):
        relative = "releases/test/regions/11.json"
        atomic_json(self.runtime.data_dir / relative, {"schemaVersion": 1, "regionCode": "11", "stations": []})
        atomic_json(self.runtime.data_dir / "manifest.json", {"schemaVersion": 1, "mode": "snapshot", "generatedAt": "2026-10-19T00:00:00Z", "regions": [{"code": "11", "path": relative}], "warnings": []})
        for path in ("/api/" + relative, "/api/regions/11.json"):
            with urlopen(self.base + path) as response:
                self.assertEqual(json.load(response)["regionCode"], "11")


class CliTests(unittest.TestCase):
    def test_no_key_exit_code_and_existing_snapshot_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "data"
            command = [sys.executable, str(ROOT / "scripts" / "collect.py"), "--output", str(output)]
            environment = {**os.environ, "DATA_GO_KR_SERVICE_KEY": ""}
            result = subprocess.run(command, env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(read_json(output / "manifest.json")["mode"], "unconfigured")
            before = (output / "manifest.json").read_bytes()
            repeated = subprocess.run(command, env=environment, capture_output=True, text=True)
            self.assertEqual(repeated.returncode, 2)
            self.assertEqual((output / "manifest.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
