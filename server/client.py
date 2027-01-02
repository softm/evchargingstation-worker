"""Official EvCharger client. No credentials or raw upstream errors are logged."""

from __future__ import annotations

from copy import copy

import json
import socket
import ssl
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Condition, Event, Lock
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import HTTPSHandler, Request, build_opener, urlopen
from xml.etree import ElementTree


API_BASE = "https://apis.data.go.kr/B552584/EvCharger"
KST = timezone(timedelta(hours=9))
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_RESPONSE_BYTES = 64 * 1024


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def atomic_json(path: Path, value: Any) -> None:
    """Publish a complete file via a same-directory atomic rename."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


class CollectionError(Exception):
    """Only locally authored messages are safe to print to public logs."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        self.code = code
        self.message = message
        self.retryable = retryable
        self.http_status = None
        super().__init__(f"{code}: {message}")


@dataclass
class Page:
    items: list[dict[str, Any]]
    total_count: int
    page_no: int | None = None


@dataclass
class Batch:
    items: list[dict[str, Any]]
    started_at: datetime
    completed_at: datetime
    total_count: int
    pages: int


ERRORS = {
    "01": "공공데이터 제공기관에서 처리 오류가 발생했습니다.",
    "04": "공공데이터 요청 또는 기관 응답 처리에 실패했습니다.",
    "05": "공공데이터 응답 시간이 초과되었습니다.",
    "10": "공공데이터 요청변수 형식을 확인해야 합니다.",
    "12": "공공데이터 API 경로를 확인해야 합니다.",
    "20": "공공데이터 활용신청 승인 및 서비스키 설정을 확인해야 합니다.",
    "22": "공공데이터 일일 호출 허용량을 초과했습니다.",
    "23": "공공데이터 초당 호출 허용량을 초과했습니다.",
    "29": "공공데이터 요청 서버의 접근이 제한되었습니다.",
    "30": "공공데이터 서비스키 등록 및 인코딩 설정을 확인해야 합니다.",
    "31": "공공데이터 서비스키 이용 기간을 확인해야 합니다.",
}


def _code(value: Any) -> str:
    code = str(value).strip()
    if re.fullmatch(r"\d{1,2}", code):
        return code.zfill(2)
    # Do not echo arbitrary upstream response text, which can contain a key.
    return "UPSTREAM_ERROR"


def _check_code(value: Any) -> None:
    code = _code(value)
    if code != "00":
        raise CollectionError(
            code,
            ERRORS.get(code, "공공데이터 API가 정상 결과를 반환하지 않았습니다."),
            retryable=code in {"01", "04", "05", "23"},
        )


def _count(value: Any, label: str) -> int:
    if isinstance(value, bool):
        raise CollectionError("INVALID_RESPONSE", f"공공데이터 {label} 형식이 올바르지 않습니다.")
    text = str(value).strip()
    if not re.fullmatch(r"\d+", text):
        raise CollectionError("INVALID_RESPONSE", f"공공데이터 {label} 형식이 올바르지 않습니다.")
    return int(text)


def _items(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict) and "item" in value:
        value = value["item"]
    if value in (None, "", {}):
        return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise CollectionError("INVALID_RESPONSE", "공공데이터 충전기 목록 형식이 올바르지 않습니다.")
    return value


def parse_response(payload: bytes) -> Page:
    """Accept the guide's flat JSON and XML, plus the gateway response wrapper."""
    if len(payload) > MAX_RESPONSE_BYTES:
        raise CollectionError("RESPONSE_TOO_LARGE", "공공데이터 응답이 허용 크기를 초과했습니다.")
    try:
        text = payload.decode("utf-8-sig").strip()
    except UnicodeError as error:
        raise CollectionError("INVALID_RESPONSE", "공공데이터 응답 문자 인코딩을 확인해야 합니다.") from error
    if not text:
        raise CollectionError("INVALID_RESPONSE", "공공데이터 응답이 비어 있습니다.")
    if text.startswith("<"):
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise CollectionError("INVALID_RESPONSE", "지원하지 않는 XML 선언이 포함되어 있습니다.")
        try:
            root = ElementTree.fromstring(text)
        except ElementTree.ParseError as error:
            raise CollectionError("INVALID_RESPONSE", "공공데이터 XML 응답을 읽을 수 없습니다.") from error
        for element in root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        gateway = root.find(".//returnReasonCode")
        if gateway is not None:
            _check_code(gateway.text)
        header = root.find("header")
        if header is None:
            header = root
        _check_code(header.findtext("resultCode"))
        body = root.find("body")
        if body is None:
            body = root
        total_value = header.findtext("totalCount")
        if total_value is None:
            total_value = body.findtext("totalCount")
        total = _count(total_value, "전체 건수")
        page_value = header.findtext("pageNo") or body.findtext("pageNo")
        result = []
        for element in body.findall(".//items/item"):
            result.append({child.tag: (child.text or "") for child in element})
        return Page(result, total, _count(page_value, "페이지 번호") if page_value is not None else None)
    try:
        document = json.loads(text)
    except (ValueError, TypeError) as error:
        raise CollectionError("INVALID_RESPONSE", "공공데이터 JSON 응답을 읽을 수 없습니다.") from error
    if not isinstance(document, dict):
        raise CollectionError("INVALID_RESPONSE", "공공데이터 JSON 최상위 형식이 올바르지 않습니다.")
    gateway = document.get("OpenAPI_ServiceResponse")
    if isinstance(gateway, dict):
        gateway_header = gateway.get("cmmMsgHeader")
        if isinstance(gateway_header, dict):
            _check_code(gateway_header.get("returnReasonCode"))
    document = document.get("response", document)
    if not isinstance(document, dict):
        raise CollectionError("INVALID_RESPONSE", "공공데이터 응답 구조가 올바르지 않습니다.")
    header = document.get("header", document)
    body = document.get("body", document)
    if not isinstance(header, dict) or not isinstance(body, dict):
        raise CollectionError("INVALID_RESPONSE", "공공데이터 응답 구조가 올바르지 않습니다.")
    _check_code(header.get("resultCode"))
    total = _count(body.get("totalCount", header.get("totalCount")), "전체 건수")
    page_value = body.get("pageNo", header.get("pageNo"))
    return Page(_items(body.get("items")), total, _count(page_value, "페이지 번호") if page_value is not None else None)


class CallBudget:
    """A run limit and persistent KST-day limit, charged before every attempt."""

    def __init__(self, per_run: int = 100, per_day: int = 1000, *, ledger: Path | None = None, clock: Callable[[], datetime] = utcnow):
        if per_run < 1 or per_day < 1:
            raise ValueError("API call budgets must be positive")
        self.per_run = per_run
        self.per_day = per_day
        self.ledger = ledger
        self.clock = clock
        self.used = 0
        self.attempts = {}
        self.retries = 0
        self._memory: dict[str, Any] = {}
        self._lock = Lock()

    def reset_run(self) -> None:
        with self._lock:
            self.used = 0
            self.attempts.clear()
            self.retries = 0

    def _used_today(self, day: str) -> int:
        if not self.ledger and not self._memory:
            return 0
        try:
            row = json.loads(self.ledger.read_text(encoding="utf-8")) if self.ledger else self._memory
            stamp = date.fromisoformat(row["date"]).isoformat()
            count = row["calls"]
            if stamp != row["date"] or stamp > day or type(count) is not int or count < 0:
                raise ValueError
            return count if stamp == day else 0
        except FileNotFoundError:
            if not self._memory:
                return 0
        except (KeyError, TypeError, ValueError, OSError):
            pass
        raise CollectionError("INVALID_LEDGER", "호출 원장을 확인할 수 없어 수집을 중지했습니다.")

    def _check_remaining(self, needed: int) -> tuple[str, int]:
        # Caller holds the same lock as consume. A check never reserves calls.
        if self.used + needed > self.per_run:
            raise CollectionError("RUN_BUDGET_EXCEEDED", "남은 실행 예산으로 요청을 완료할 수 없습니다.")
        day = self.clock().astimezone(KST).date().isoformat()
        used = self._used_today(day)
        if self._memory.get("date") == day and used < self._memory["calls"]:
            raise CollectionError("INVALID_LEDGER", "당일 호출 누계가 감소하여 수집을 중지했습니다.")
        if used + needed > self.per_day:
            raise CollectionError("DAILY_BUDGET_EXCEEDED", "남은 일일 예산으로 요청을 완료할 수 없습니다.")
        return day, used

    def check_pages(self, remaining: int) -> None:
        # Fail before starting an impossible batch. Retries still pay individually.
        with self._lock:
            self._check_remaining(remaining)

    def consume(self, operation: str = "other", *, retry: bool = False) -> None:
        # A full inventory requests at most a few pages concurrently. Protect
        # the per-run budget AND the on-disk KST ledger under the same lock.
        with self._lock:
            day, used = self._check_remaining(1)
            updated = {"date": day, "calls": used + 1}
            if self.ledger:
                atomic_json(self.ledger, updated)
            self._memory = updated
            self.used += 1
            self.attempts[operation] = self.attempts.get(operation, 0) + 1
            self.retries += int(retry)


STATUS_CONNECT_SECONDS = 8


class _StatusConnectTimeout(TimeoutError):
    """Connection setup expired before the API request could be sent."""


class _ObservedConnection(HTTPSConnection):
    """Mark failures at the socket boundary without retaining URLs or messages."""
    def connect(self):
        try:
            super().connect()
        except (OSError, HTTPException) as error:
            error.ev_stage = "connect"
            raise

    def getresponse(self):
        try:
            return super().getresponse()
        except (OSError, HTTPException) as error:
            error.ev_stage = "headers"
            raise


class _StatusConnection(_ObservedConnection):
    connect_seconds = STATUS_CONNECT_SECONDS

    def connect(self):
        # Reserve time for a fresh runner before the 10-minute checkpoint expires.
        # Keep the provider's existing, longer wait for headers and body.
        read_timeout = self.timeout
        self.timeout = min(self.connect_seconds, read_timeout)
        try:
            super().connect()
        except TimeoutError:
            raise _StatusConnectTimeout() from None
        finally:
            self.timeout = read_timeout
        self.sock.settimeout(read_timeout)


class _ObservedHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_ObservedConnection, req, context=self._context)


class _RetryStatusConnection(_StatusConnection):
    connect_seconds = 4


class _StatusHTTPSHandler(HTTPSHandler):
    connection = _StatusConnection

    def https_open(self, req):
        return self.do_open(self.connection, req, context=self._context)


class _RetryStatusHTTPSHandler(_StatusHTTPSHandler):
    connection = _RetryStatusConnection


class _InventoryAborted(Exception):
    """A sibling already failed this batch and will surface the original error."""


class _InventoryGate:
    """Drain concurrent pages before a last retry, without adding calls."""
    def __init__(self, workers):
        self.condition = Condition()
        self.active = self.waiting = 0
        self.exclusive = False
        self.limit = workers
        self.reset_pages = set()

    def header_reset(self, page):
        # #976 and #982 saw resets across multiple inventory pages before
        # exhausting a late page. Drain naturally, never cancel accepted work.
        with self.condition:
            if self.limit <= 2:
                return
            self.reset_pages.add(page)
            if len(self.reset_pages) >= 2:
                self.limit = 2
                print('EV inventory parallelism reduced to 2 after header resets', flush=True)

    def enter(self):
        with self.condition:
            self.condition.wait_for(lambda: not self.waiting and not self.exclusive
                                    and self.active < self.limit)
            self.active += 1

    def isolate(self):
        with self.condition:
            # Drop our shared position before waiting. Two pages can both
            # reach the final attempt and must not wait on each other.
            self.active -= 1
            self.waiting += 1
            self.condition.wait_for(lambda: not self.active)
            self.waiting -= 1
            self.active = 1
            self.exclusive = True

    def leave(self):
        with self.condition:
            self.active -= 1
            self.exclusive = False
            self.condition.notify_all()


class OpenDataClient:
    def __init__(
        self,
        service_key: str,
        *,
        budget: CallBudget | None = None,
        page_size: int = 9999,
        timeout: int = 30,
        retries: int = 2,
        network_retry_timeout: int | None = None,
        status_page_size: int | None = None,
        opener: Callable[..., Any] = urlopen,
        clock: Callable[[], datetime] = utcnow,
        sleeper: Callable[[float], None] = time.sleep,
        inventory_workers: int = 1,
        fast_connect_retry: bool = False,
    ):
        if not service_key.strip():
            raise CollectionError("UNCONFIGURED", "DATA_GO_KR_SERVICE_KEY 설정이 필요합니다.")
        if not 10 <= page_size <= 9999:
            raise ValueError("page_size must be between 10 and 9999")
        if not isinstance(inventory_workers, int) or not 1 <= inventory_workers <= 4:
            raise ValueError("inventory_workers must be between 1 and 4")
        # unquote (not unquote_plus) preserves '+' in a decoded service key.
        self._service_key = unquote(service_key.strip())
        self.budget = budget or CallBudget()
        if status_page_size is not None and not 10 <= status_page_size <= 9999:
            raise ValueError("status_page_size must be between 10 and 9999")
        self.status_page_size = status_page_size
        self.page_size = page_size
        self.timeout = timeout
        self.network_retry_timeout = network_retry_timeout
        # Batch-local copies share telemetry with the caller, never exception text.
        self.connect_timeouts = []
        # Only the minute audit opts in. Shallow batch copies share the trace.
        self._inventory_abort: Event | None = None
        self._inventory_gate: _InventoryGate | None = None
        self.request_trace = None
        self.request_deadline = None
        self.retry_network_only = False
        self.retries = retries
        self.opener = opener
        self.clock = clock
        self.sleeper = sleeper
        self.inventory_workers = inventory_workers
        self.fast_connect_retry = fast_connect_retry

    def _page(self, operation: str, page_no: int, parameters: dict[str, Any]) -> Page:
        abort = self._inventory_abort
        if operation not in {"getChargerInfo", "getChargerStatus"}:
            raise ValueError("Unsupported EvCharger operation")
        if operation == "getChargerStatus" and not 1 <= int(parameters.get("period", 5)) <= 10:
            raise ValueError("period must be between 1 and 10 minutes")
        allowed = {"period", "zcode", "zscode", "kind", "kindDetail", "statId", "chgerId"}
        if set(parameters) - allowed:
            raise ValueError("Unsupported EvCharger parameter")
        query = {
            "serviceKey": self._service_key,
            "pageNo": page_no,
            "numOfRows": self.page_size,
            "dataType": "JSON",
            **{key: value for key, value in parameters.items() if value is not None and value != ""},
        }
        request = Request(f"{API_BASE}/{operation}?{urlencode(query)}", headers={"Accept": "application/json, application/xml", "User-Agent": "evchargingstation/1.0"})
        # Leave time for a new runner to cover the original checkpoint even
        # after three timeouts. Full inventory uses its own timeout policy.
        bounded = operation == "getChargerStatus" and self.status_page_size and self.network_retry_timeout
        opener = self.opener
        # A fresh inventory can hit the same dead connection as a status
        # request. Limit setup only. Preserve 30/60/60 for inventory reads
        # and keep inventory failures out of the status rotation signal.
        inventory_probe = (operation == "getChargerInfo" and self.status_page_size
                           and self.network_retry_timeout)
        if (bounded or inventory_probe) and opener is urlopen:
            # Each parallel inventory page opens a fresh connection. Bound setup
            # even on late pages, without cutting short a slow inventory read.
            parallel_inventory = inventory_probe and self._inventory_gate is not None
            handler = _StatusHTTPSHandler if page_no == 1 or parallel_inventory else _ObservedHTTPSHandler
            opener = build_opener(handler()).open
        # Give the first attempt 30s instead of 20s, borrowing 10s from
        # the final retry. Keep the production 80s timeout sum.
        large_first = bounded and page_no == 1 and self.page_size >= 7500 and self.retries == 2
        # Only the first production delta may rotate early. Preserve full
        # setup time after any response, mixed error, or inventory request.
        fast_delta = (large_first and self.fast_connect_retry and self.opener is urlopen
                      and not self.budget.used and not self.connect_timeouts)
        timeout = min(30 if large_first else 20, self.timeout) if bounded else self.timeout
        header_resets = 0
        for attempt in range(self.retries + 1):
            if (inventory_probe and self._inventory_gate is not None
                    and attempt == self.retries == 2 and header_resets == 2):
                self._inventory_gate.isolate()
                # Recheck deadline and sibling failure before charging.
            if self.request_deadline is not None and time.time() >= self.request_deadline:
                raise CollectionError("SLOT_OVERRUN", "The minute ended before this attempt.")
            if abort is not None and abort.is_set():
                raise _InventoryAborted()
            fast = fast_delta and attempt > 0 and len(self.connect_timeouts) == attempt
            attempt_opener = build_opener(_RetryStatusHTTPSHandler()).open if fast else opener
            self.budget.consume(operation, retry=attempt > 0)
            trace = None
            if self.request_trace is not None:
                trace = dict(operation=operation, page=page_no, attempt=attempt+1, rows=self.page_size,
                             period=parameters.get("period", 0), start=time.time())
                self.request_trace.append(trace)
            stage = "request"
            setup_timeout = False
            started = time.monotonic()
            try:
                with attempt_opener(request, timeout=timeout) as response:
                    stage = "body"
                    payload = response.read(MAX_RESPONSE_BYTES + 1)
                if trace is not None:
                    trace["response"] = time.time()
                return parse_response(payload)
            except HTTPError as error:
                if trace is not None:
                    trace.update(kind="http", status=error.code)
                failure = CollectionError("HTTP_ERROR", f"공공데이터 서버가 HTTP {int(error.code)} 오류를 반환했습니다.", retryable=error.code == 429 or 500 <= error.code < 600)
                failure.http_status = error.code
                try:
                    with error:
                        error_payload = error.read(MAX_ERROR_RESPONSE_BYTES + 1)
                    if len(error_payload) <= MAX_ERROR_RESPONSE_BYTES:
                        try:
                            parse_response(error_payload)
                        except CollectionError as upstream:
                            # Only known provider codes and locally authored
                            # messages may replace the generic HTTP diagnosis.
                            if upstream.code in ERRORS:
                                failure = upstream
                except (OSError, HTTPException, ValueError, RecursionError):
                    # Missing, unreadable or malformed bodies retain HTTP status.
                    pass
            except (URLError, TimeoutError, OSError, HTTPException) as exc:
                reason = getattr(exc, "reason", exc)
                setup_timeout = isinstance(reason, _StatusConnectTimeout)
                if (stage == "request" and isinstance(reason, ConnectionResetError)
                        and getattr(reason, "ev_stage", None) == "headers"):
                    header_resets += 1
                    if inventory_probe and self._inventory_gate is not None:
                        self._inventory_gate.header_reset(page_no)
                if operation == "getChargerStatus" and page_no == 1 and setup_timeout:
                    self.connect_timeouts.append(attempt+1)
                # Never include a raw exception, URL, credentials or response body.
                if trace is not None or os.environ.get("EV_COMPARE_INPUT") == "true":
                    category = "timeout" if isinstance(reason, TimeoutError) else "transport"
                    if isinstance(reason, socket.gaierror):
                        category = "dns"
                    elif isinstance(reason, ssl.SSLError):
                        category = "tls"
                    elif isinstance(reason, ConnectionResetError):
                        category = "reset"
                    elif isinstance(reason, ConnectionRefusedError):
                        category = "refused"
                    if isinstance(reason, _StatusConnectTimeout):
                        stage = "connect"
                        timeout = min(timeout, _RetryStatusConnection.connect_seconds if fast else STATUS_CONNECT_SECONDS)
                    elif stage == "request":
                        stage = getattr(reason, "ev_stage", stage)
                    if trace is not None:
                        trace.update(kind=category, stage=stage)
                if os.environ.get("EV_COMPARE_INPUT") == "true":
                    print("EV network", operation, "page", page_no, "attempt", attempt+1,
                          "window", parameters.get("period", 0), "rows", self.page_size, "seconds", timeout,
                          category, "stage", stage, "elapsed", round(time.monotonic() - started, 2), flush=True)
                failure = CollectionError("NETWORK_ERROR", "공공데이터 서버 연결 또는 응답 수신에 실패했습니다.", retryable=True)
            except CollectionError as error:
                failure = error
                if trace is not None:
                    trace["kind"] = "invalid_response"
            finally:
                if trace is not None:
                    trace["finish"] = time.time()
            # Keep charges and diagnostics for in-flight requests. Once the
            # batch is unusable, do not back off or start another attempt.
            if abort is not None and abort.is_set():
                raise _InventoryAborted()
            if (not failure.retryable or attempt >= self.retries or
                    (self.retry_network_only and failure.code != "NETWORK_ERROR")):
                raise failure from None
            # Local to this page, including when inventory workers run in parallel.
            timeout = self.timeout
            if failure.code == "NETWORK_ERROR" and self.network_retry_timeout:
                timeout = min(30, self.network_retry_timeout) if bounded else self.network_retry_timeout
                # No response accepted yet. A smaller page is safe only on the
                # first request of this isolated batch, never after page 1.
                # Connection setup sent no page request. Shrinking it cannot
                # help connect, but can force extra pages after reconnection.
                if (not setup_timeout and operation == "getChargerStatus" and page_no == 1
                        and self.status_page_size and self.page_size > 2500):
                    self.page_size = 5000 if self.page_size > 5000 else max(2500, self.page_size // 2)
                    query["numOfRows"] = self.page_size
                    request = Request(f"{API_BASE}/{operation}?{urlencode(query)}", headers=dict(request.header_items()))
            if large_first and attempt == 1:
                timeout = min(20, timeout)
            delay = min(2 ** attempt, 4)
            if self.request_deadline is not None and time.time() + delay >= self.request_deadline:
                if trace is not None:
                    trace["retryBlocked"] = "SLOT_OVERRUN"
                raise failure from None
            self.sleeper(delay)
        raise AssertionError("unreachable")

    def _parallel_inventory(self, **parameters: Any) -> Batch:
        """Bounded parallel full inventory: keep whole-page checks before publication."""
        started = self.clock()
        first = self._page("getChargerInfo", 1, parameters)
        if first.page_no not in (None, 1) or first.total_count < 0:
            raise CollectionError("PAGE_MISMATCH", "전체 목록의 첫 페이지 번호가 올바르지 않습니다.")
        total = first.total_count
        expected_pages = max(1, (total + self.page_size - 1) // self.page_size)
        if len(first.items) != min(self.page_size, total):
            raise CollectionError("INCOMPLETE_PAGE", "전체 목록 첫 페이지의 항목 수가 누락됐습니다.")
        received = [{**item, "_observedAt": iso(self.clock())} for item in first.items]

        # Keep the signal local to this batch, including for client subclasses.
        worker = copy(self)
        failed = worker._inventory_abort = Event()
        gate = worker._inventory_gate = _InventoryGate(self.inventory_workers)

        def read(number: int) -> list[dict[str, Any]]:
            page = worker._page("getChargerInfo", number, parameters)
            if page.page_no not in (None, number) or page.total_count != total:
                raise CollectionError("INCONSISTENT_PAGES", "전국 목록 수집 중 페이지 또는 전체 건수가 달라졌습니다.")
            expected_rows = min(self.page_size, total - (number - 1) * self.page_size)
            if len(page.items) != expected_rows:
                raise CollectionError("INCOMPLETE_PAGE", "전국 목록에 페이지 항목이 누락됐습니다.")
            observed = iso(self.clock())
            return [{**item, "_observedAt": observed} for item in page.items]

        if expected_pages > 1:
            self.budget.check_pages(expected_pages - 1)
            # map yields in page order. Signal terminal errors in the worker
            # so a slow earlier page cannot keep the rest of the queue active.
            def guarded_read(number: int) -> list[dict[str, Any]]:
                gate.enter()
                try:
                    if failed.is_set():
                        return []
                    return read(number)
                except _InventoryAborted:
                    # pool.map still raises the sibling's terminal error.
                    return []
                except Exception:
                    failed.set()
                    raise
                finally:
                    gate.leave()

            # Only the inventory is parallelized. The rolling 10-minute state
            # window is still fetched sequentially to preserve its semantics.
            with ThreadPoolExecutor(max_workers=self.inventory_workers) as pool:
                for chunk in pool.map(guarded_read, range(2, expected_pages + 1)):
                    received.extend(chunk)
        if len(received) != total:
            raise CollectionError("INCOMPLETE_PAGE", "전체 충전기 개수가 제공기관의 건수와 다릅니다.")
        return Batch(received, started, self.clock(), total, expected_pages)

    def fetch_all(self, operation: str, **parameters: Any) -> Batch:
        if operation == "getChargerStatus" and self.status_page_size:
            # One batch-local cursor and the original account-wide call budget.
            batch = copy(self)
            batch.page_size = min(self.page_size, self.status_page_size)
            result = batch._fetch_pages(operation, **parameters)
            if os.environ.get("EV_COMPARE_INPUT") == "true":
                print("EV status window", parameters.get("period", 0), "rows", batch.page_size,
                      "pages", result.pages, "elapsed", round((result.completed_at-result.started_at).total_seconds(), 2), flush=True)
            return result
        return self._fetch_pages(operation, **parameters)

    def _fetch_pages(self, operation: str, **parameters: Any) -> Batch:
        if operation == "getChargerInfo" and self.inventory_workers > 1:
            return self._parallel_inventory(**parameters)
        started = self.clock()
        result: list[dict[str, Any]] = []
        expected: int | None = None
        maximum_total = 0
        page_no = 1
        while True:
            page = self._page(operation, page_no, parameters)
            observed_at = iso(self.clock())
            if page.page_no is not None and page.page_no != page_no:
                raise CollectionError("PAGE_MISMATCH", "공공데이터가 요청한 페이지와 다른 페이지를 반환했습니다.")
            if expected is None:
                expected = page.total_count
            elif operation == "getChargerInfo" and page.total_count != expected:
                raise CollectionError("INCONSISTENT_PAGES", "수집 중 전체 건수가 변경되어 완전한 목록을 확정하지 못했습니다.")
            maximum_total = max(maximum_total, page.total_count)
            # A status query's relative time window moves while pages are fetched.
            # Validate the current page, then scan the largest observed page range.
            remaining = max(page.total_count - (page_no - 1) * self.page_size, 0)
            expected_rows = min(self.page_size, remaining)
            if len(page.items) != expected_rows:
                raise CollectionError("INCOMPLETE_PAGE", "공공데이터 페이지의 실제 항목 수가 전체 건수와 맞지 않습니다.")
            if page_no == 1 and maximum_total > self.page_size:
                self.budget.check_pages((maximum_total - 1) // self.page_size)
            for item in page.items:
                result.append({**item, "_observedAt": observed_at})
            if page_no * self.page_size >= maximum_total:
                return Batch(result, started, self.clock(), maximum_total, page_no)
            page_no += 1
