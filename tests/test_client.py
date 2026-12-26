"""Mocked API tests for transport, pagination, retries, quota safety, and E2E pipeline."""

from __future__ import annotations

import gzip
import http.client
import http.server
import io
import json
import logging
import ssl
import threading
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import Message
from email.utils import format_datetime
from typing import IO, Any, cast

import pytest

from ksense_assessment import PatientsPage, TransportError, __version__, assess_patients
from ksense_assessment.client import (
    ApiError,
    DemoMedClient,
    HttpResponse,
    UrllibTransport,
    _NoRedirectHandler,
    _normalize_patients_page,
    _parse_retry_after_body,
)
from ksense_assessment.models import AlertLists


@dataclass
class RecordedRequest:
    """Captured outgoing HTTP request from FakeTransport."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None


class FakeTransport:
    """Deterministic scripted HTTP transport for testing DemoMedClient without network I/O."""

    def __init__(
        self,
        responses: list[HttpResponse | Exception],
        *,
        on_request: Callable[[int], None] | None = None,
    ) -> None:
        self._responses = list(responses)
        self._on_request = on_request
        self.requests: list[RecordedRequest] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        self.requests.append(RecordedRequest(method, url, dict(headers), body))
        if not self._responses:
            raise AssertionError(f"Unexpected extra request: {method} {url}")
        outcome = self._responses.pop(0)
        if self._on_request is not None:
            self._on_request(len(self.requests))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _json_response(
    status: int,
    payload: Any,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    return HttpResponse(status=status, headers=dict(headers or {}), body=json.dumps(payload))


def _make_client(
    transport: FakeTransport,
    *,
    sleeps: list[float],
    max_retries: int = 4,
    base_backoff_seconds: float = 1.0,
    max_backoff_seconds: float = 16.0,
    max_rate_limit_wait_seconds: float = 65.0,
    min_request_interval_seconds: float = 0.0,
    jitter_fn: Callable[[float, float], float] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
) -> DemoMedClient:
    return DemoMedClient(
        api_key="test-key-123",
        base_url="https://example.test/api",
        transport=transport,
        max_retries=max_retries,
        base_backoff_seconds=base_backoff_seconds,
        max_backoff_seconds=max_backoff_seconds,
        max_rate_limit_wait_seconds=max_rate_limit_wait_seconds,
        min_request_interval_seconds=min_request_interval_seconds,
        sleep_fn=sleeps.append,
        jitter_fn=jitter_fn or (lambda low, high: low),
        monotonic_fn=monotonic_fn or (lambda: 0.0),
    )


def _make_headers(items: dict[str, str]) -> Message:
    msg = Message()
    for key, value in items.items():
        msg[key] = value
    return msg


class _TrackingStream:
    """Minimal byte stream tracking close() and supporting scripted read errors."""

    def __init__(self, data: bytes, *, read_error: Exception | None = None) -> None:
        self._buf = io.BytesIO(data)
        self._read_error = read_error
        self.closed = False

    def read(self, amt: int = -1) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        return self._buf.read(amt)

    def close(self) -> None:
        self.closed = True
        self._buf.close()


class _FakeUrlopenResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        body: bytes = b"{}",
        read_error: Exception | None = None,
    ) -> None:
        self.status = status
        self.headers = _make_headers(headers or {})
        self._stream = _TrackingStream(body, read_error=read_error)
        self.closed = False

    def read(self, amt: int = -1) -> bytes:
        return self._stream.read(amt)

    def __enter__(self) -> _FakeUrlopenResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.closed = True
        self._stream.close()


class _StubOpener(urllib.request.OpenerDirector):
    def __init__(self, outcome: Any) -> None:
        super().__init__()
        self._outcome = outcome
        self.calls: list[tuple[urllib.request.Request, float | None]] = []

    def open(
        self,
        fullurl: str | urllib.request.Request,
        data: Any = None,
        timeout: float | None = None,
    ) -> Any:
        assert isinstance(fullurl, urllib.request.Request)
        self.calls.append((fullurl, timeout))
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class TestUrllibTransport:
    def test_success_2xx_forwards_request_and_decodes_utf8_and_bom(self) -> None:
        fake_resp = _FakeUrlopenResponse(
            status=200,
            headers={"Content-Type": "application/json", "X-Test": "ok"},
            body=b"\xef\xbb\xbf" + '{"ok": "caf\u00e9"}'.encode(),
        )
        opener = _StubOpener(fake_resp)
        transport = UrllibTransport(opener=opener)

        response = transport.request(
            "POST",
            "https://example.test/api/submit",
            headers={"x-api-key": "secret", "Content-Type": "application/json"},
            body=b'{"a": 1}',
            timeout=9.5,
        )

        assert response.status == 200
        assert response.header("x-test") == "ok"
        assert response.body == '{"ok": "caf\u00e9"}'
        assert fake_resp.closed is True
        assert len(opener.calls) == 1
        req, timeout = opener.calls[0]
        assert req.get_method() == "POST"
        assert req.full_url == "https://example.test/api/submit"
        assert req.data == b'{"a": 1}'
        assert req.get_header("X-api-key") == "secret"
        assert timeout == 9.5

    def test_http_error_returns_response_and_closes_handle(self) -> None:
        stream = _TrackingStream(b'{"error":"slow down"}')
        err = urllib.error.HTTPError(
            "https://example.test/api/patients",
            429,
            "Too Many Requests",
            cast(http.client.HTTPMessage, _make_headers({"Retry-After": "4"})),
            cast(IO[bytes], stream),
        )
        transport = UrllibTransport(opener=_StubOpener(err))

        response = transport.request("GET", "https://example.test/api/patients", headers={})

        assert response.status == 429
        assert response.header("retry-after") == "4"
        assert response.body == '{"error":"slow down"}'
        assert stream.closed is True

    def test_http_error_with_none_fp_returns_empty_body_and_closes(self) -> None:
        err = urllib.error.HTTPError(
            "https://example.test/api/patients",
            502,
            "Bad Gateway",
            cast(http.client.HTTPMessage, _make_headers({})),
            None,
        )
        err.fp = cast(Any, None)
        transport = UrllibTransport(opener=_StubOpener(err))

        response = transport.request("GET", "https://example.test/api/patients", headers={})

        assert response.status == 502
        assert response.body == ""

    @pytest.mark.parametrize(
        "read_exc",
        [
            http.client.IncompleteRead(b"partial"),
            TimeoutError("read timed out"),
        ],
    )
    def test_http_error_body_read_failure_wraps_transport_error_and_closes(
        self,
        read_exc: Exception,
    ) -> None:
        stream = _TrackingStream(b"unused", read_error=read_exc)
        err = urllib.error.HTTPError(
            "https://example.test/api/patients",
            502,
            "Bad Gateway",
            cast(http.client.HTTPMessage, _make_headers({})),
            cast(IO[bytes], stream),
        )
        transport = UrllibTransport(opener=_StubOpener(err))

        with pytest.raises(TransportError, match="HTTP 502"):
            transport.request("GET", "https://example.test/api/patients", headers={})

        assert stream.closed is True

    @pytest.mark.parametrize(
        "exc",
        [
            urllib.error.URLError("dns lookup failed"),
            http.client.IncompleteRead(b"chunk"),
            http.client.BadStatusLine("bad status"),
            TimeoutError("timed out"),
            OSError("connection reset"),
        ],
    )
    def test_network_and_http_client_exceptions_wrapped_in_retryable_transport_error(
        self,
        exc: Exception,
    ) -> None:
        transport_open = UrllibTransport(opener=_StubOpener(exc))
        with pytest.raises(TransportError, match="Network error") as open_info:
            transport_open.request("GET", "https://example.test/api/patients", headers={})
        assert open_info.value.retryable is True

        resp_read_fail = _FakeUrlopenResponse(read_error=exc)
        transport_read = UrllibTransport(opener=_StubOpener(resp_read_fail))
        with pytest.raises(TransportError, match="Network error") as read_info:
            transport_read.request("GET", "https://example.test/api/patients", headers={})
        assert read_info.value.retryable is True
        assert resp_read_fail.closed is True

    @pytest.mark.parametrize(
        "exc",
        [
            http.client.InvalidURL("bad url"),
            ssl.SSLCertVerificationError("cert verify failed"),
            urllib.error.URLError(ssl.SSLCertVerificationError("wrapped cert failure")),
            urllib.error.URLError(http.client.InvalidURL("wrapped invalid url")),
        ],
    )
    def test_deterministic_url_and_tls_errors_fail_fast_without_retrying(
        self,
        exc: Exception,
    ) -> None:
        opener = _StubOpener(exc)
        transport = UrllibTransport(opener=opener)
        sleeps: list[float] = []
        client = DemoMedClient(
            api_key="test-key-123",
            base_url="https://example.test/api",
            transport=transport,
            max_retries=4,
            sleep_fn=sleeps.append,
            jitter_fn=lambda low, high: low,
            monotonic_fn=lambda: 0.0,
        )

        with pytest.raises(ApiError, match="1 attempt"):
            client.fetch_patients_page(page=1, limit=5)

        assert len(opener.calls) == 1
        assert sleeps == []

    def test_gzip_and_deflate_decompression_and_error_handling(self) -> None:
        payload_bytes = b'\xef\xbb\xbf{"data": [{"patient_id": "P1"}]}'

        gz_resp = _FakeUrlopenResponse(
            headers={"Content-Encoding": "gzip"},
            body=gzip.compress(payload_bytes),
        )
        out_gz = UrllibTransport(opener=_StubOpener(gz_resp)).request(
            "GET", "https://example.test/api/patients", headers={}
        )
        assert out_gz.body == '{"data": [{"patient_id": "P1"}]}'

        zlib_resp = _FakeUrlopenResponse(
            headers={"Content-Encoding": "deflate"},
            body=zlib.compress(payload_bytes),
        )
        out_zlib = UrllibTransport(opener=_StubOpener(zlib_resp)).request(
            "GET", "https://example.test/api/patients", headers={}
        )
        assert out_zlib.body == '{"data": [{"patient_id": "P1"}]}'

        raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_bytes = raw_deflate.compress(payload_bytes) + raw_deflate.flush()
        raw_resp = _FakeUrlopenResponse(
            headers={"Content-Encoding": "deflate"},
            body=raw_bytes,
        )
        out_raw = UrllibTransport(opener=_StubOpener(raw_resp)).request(
            "GET", "https://example.test/api/patients", headers={}
        )
        assert out_raw.body == '{"data": [{"patient_id": "P1"}]}'

        bad_gz = _FakeUrlopenResponse(headers={"Content-Encoding": "gzip"}, body=b"not-gzip")
        with pytest.raises(TransportError, match="gzip"):
            UrllibTransport(opener=_StubOpener(bad_gz)).request(
                "GET", "https://example.test/api/patients", headers={}
            )

        bad_deflate = _FakeUrlopenResponse(
            headers={"Content-Encoding": "deflate"},
            body=b"not-deflate",
        )
        with pytest.raises(TransportError, match="deflate"):
            UrllibTransport(opener=_StubOpener(bad_deflate)).request(
                "GET", "https://example.test/api/patients", headers={}
            )

    def test_max_response_bytes_caps_raw_error_and_decompressed_bombs(self) -> None:
        with pytest.raises(ValueError, match="max_response_bytes"):
            UrllibTransport(max_response_bytes=0)
        with pytest.raises(ValueError, match="max_response_bytes"):
            UrllibTransport(max_response_bytes=True)

        big_200 = _FakeUrlopenResponse(body=b"x" * 65)
        with pytest.raises(TransportError, match="maximum allowed size"):
            UrllibTransport(opener=_StubOpener(big_200), max_response_bytes=64).request(
                "GET", "https://example.test/api/patients", headers={}
            )

        err_stream = _TrackingStream(b"e" * 65)
        big_err = urllib.error.HTTPError(
            "https://example.test/api/patients",
            500,
            "Server Error",
            cast(http.client.HTTPMessage, _make_headers({})),
            cast(IO[bytes], err_stream),
        )
        with pytest.raises(TransportError, match="maximum allowed size"):
            UrllibTransport(opener=_StubOpener(big_err), max_response_bytes=64).request(
                "GET", "https://example.test/api/patients", headers={}
            )
        assert err_stream.closed is True

        # Highly compressible gzip/deflate bombs: compressed < 64 bytes, decompressed > 64 bytes
        bomb_plain = b"A" * 1024
        gz_bomb = _FakeUrlopenResponse(
            headers={"Content-Encoding": "gzip"},
            body=gzip.compress(bomb_plain),
        )
        with pytest.raises(TransportError, match="maximum allowed size"):
            UrllibTransport(opener=_StubOpener(gz_bomb), max_response_bytes=64).request(
                "GET", "https://example.test/api/patients", headers={}
            )

        deflate_bomb = _FakeUrlopenResponse(
            headers={"Content-Encoding": "deflate"},
            body=zlib.compress(bomb_plain),
        )
        with pytest.raises(TransportError, match="maximum allowed size"):
            UrllibTransport(opener=_StubOpener(deflate_bomb), max_response_bytes=64).request(
                "GET", "https://example.test/api/patients", headers={}
            )

    def test_default_opener_uses_no_redirect_handler(self) -> None:
        default_transport = UrllibTransport()
        handlers = cast(list[object], vars(default_transport._opener)["handlers"])
        redirect_handlers = [
            handler
            for handler in handlers
            if isinstance(handler, urllib.request.HTTPRedirectHandler)
        ]
        assert len(redirect_handlers) == 1
        assert isinstance(redirect_handlers[0], _NoRedirectHandler)


class TestLoopbackHttpServer:
    """Fast 127.0.0.1 loopback socket tests exercising real urllib/http.client behavior."""

    def test_real_302_redirect_blocked_gzip_bom_and_chunked_incomplete_read(self) -> None:
        paths_seen: list[str] = []
        chunked_attempts = 0

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                return None

            def do_GET(self) -> None:
                nonlocal chunked_attempts
                paths_seen.append(self.path)

                if self.path.startswith("/redirect"):
                    body = b"Moved"
                    self.send_response(302)
                    self.send_header("Location", "/secret-target")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path.startswith("/secret-target"):
                    body = b"should never be reached"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path.startswith("/patients"):
                    chunked_attempts += 1
                    if chunked_attempts == 1:
                        # Truncated chunked response triggers real http.client.IncompleteRead
                        self.wfile.write(
                            b"HTTP/1.1 200 OK\r\n"
                            b"Transfer-Encoding: chunked\r\n"
                            b"Connection: close\r\n\r\n"
                            b"20\r\n"
                            b'{"data": ['
                        )
                        self.wfile.flush()
                        self.close_connection = True
                        return

                    raw_json = (
                        b"\xef\xbb\xbf"
                        + json.dumps(
                            {
                                "data": [{"patient_id": "LOOP001"}],
                                "pagination": {"hasNext": False, "total": 1},
                            }
                        ).encode("utf-8")
                    )
                    gz_body = gzip.compress(raw_json)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(gz_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(gz_body)
                    return

                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = cast(tuple[str, int], server.server_address)[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _NoRedirectHandler(),
            )
            transport = UrllibTransport(opener=opener)
            base_url = f"http://127.0.0.1:{port}"

            # 1) Real 302 is NOT followed (x-api-key never forwarded to /secret-target)
            redir_resp = transport.request(
                "GET",
                f"{base_url}/redirect",
                headers={"x-api-key": "loopback-secret"},
                timeout=5.0,
            )
            assert redir_resp.status == 302
            assert redir_resp.header("location") == "/secret-target"
            assert "/secret-target" not in paths_seen

            # 2) Real IncompleteRead on attempt 1 retries cleanly and decodes gzip + UTF-8 BOM
            sleeps: list[float] = []
            client = DemoMedClient(
                api_key="loopback-secret",
                base_url=base_url,
                transport=transport,
                max_retries=2,
                base_backoff_seconds=0.0,
                min_request_interval_seconds=0.0,
                sleep_fn=sleeps.append,
                jitter_fn=lambda low, high: low,
            )
            patients = client.fetch_all_patients(limit=5)
            assert [p["patient_id"] for p in patients] == ["LOOP001"]
            assert chunked_attempts == 2
            assert sleeps == [0.0]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


class TestPaginationAndEnvelopeNormalization:
    def test_fetches_all_pages_and_deduplicates_patients_with_warning(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [
                            {"patient_id": "DEMO001", "age": 45},
                            {"patient_id": "DEMO002", "age": 67},
                        ],
                        "pagination": {
                            "page": 1,
                            "limit": 2,
                            "total": 3,
                            "totalPages": 2,
                            "hasNext": True,
                        },
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [
                            {"patient_id": "DEMO002", "age": 67},
                            {"patient_id": "DEMO003", "age": 34},
                        ],
                        "pagination": {
                            "page": 2,
                            "limit": 2,
                            "total": 3,
                            "totalPages": 2,
                            "hasNext": False,
                        },
                    },
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps)

        with caplog.at_level(logging.WARNING):
            patients = client.fetch_all_patients(limit=2)

        assert [p["patient_id"] for p in patients] == ["DEMO001", "DEMO002", "DEMO003"]
        assert client.last_expected_total == 3
        assert "Duplicate patient_id DEMO002" in caplog.text
        assert len(transport.requests) == 2
        assert transport.requests[0].url == "https://example.test/api/patients?page=1&limit=2"
        assert transport.requests[1].url == "https://example.test/api/patients?page=2&limit=2"
        assert transport.requests[0].headers["x-api-key"] == "test-key-123"
        assert transport.requests[0].headers["User-Agent"] == f"ksense-assessment/{__version__}"

    def test_deduplicate_false_preserves_duplicates_for_assess_patients(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1", "age": 45}],
                        "pagination": {"hasNext": True, "total": 2},
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [
                            {"patient_id": "P1", "age": 45},
                            {"patient_id": "P2", "age": 67},
                        ],
                        "pagination": {"hasNext": False, "total": 2},
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        records = client.fetch_all_patients(limit=2, deduplicate=False)
        assert [r["patient_id"] for r in records] == ["P1", "P1", "P2"]

        summary = assess_patients(records)
        assert len(summary.assessments) == 2
        assert summary.duplicate_records == 1

    def test_handles_inconsistent_envelope_keys_and_bare_list(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "patients": [{"patient_id": "P1"}, {"patient_id": "P2"}],
                        "pagination": {"has_next": True, "total_pages": 2},
                    },
                ),
                _json_response(200, [{"patient_id": "P3"}]),
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=2)
        assert [p["patient_id"] for p in patients] == ["P1", "P2", "P3"]

    def test_handles_items_results_records_has_more_and_null_primary_key_fallback(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": None,
                        "patients": [{"patient_id": "P1"}],
                        "meta": {"hasMore": True, "totalPages": 4},
                    },
                ),
                _json_response(
                    200,
                    {
                        "items": [{"patient_id": "P2"}],
                        "paging": {"has_more": True},
                    },
                ),
                _json_response(
                    200,
                    {
                        "results": [{"patient_id": "P3"}],
                        "pageInfo": {"hasNextPage": True},
                    },
                ),
                _json_response(
                    200,
                    {
                        "records": [{"patient_id": "P4"}],
                        "pagination": {"page": 4},
                        "hasNext": False,
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=1)
        assert [p["patient_id"] for p in patients] == ["P1", "P2", "P3", "P4"]

    def test_handles_nested_data_object_envelope_and_page_limit_alias(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": {
                            "patients": [{"patient_id": "P1"}],
                            "pagination": {"hasNext": False, "totalPages": 1, "perPage": 5},
                        }
                    },
                )
            ]
        )
        client = _make_client(transport, sleeps=[])

        page = client.fetch_patients_page(page=1, limit=20)
        assert isinstance(page, PatientsPage)
        assert page.raw_count == 1
        assert page.has_next is False
        assert page.total_pages == 1
        assert page.page_limit == 5
        assert [r["patient_id"] for r in page.records] == ["P1"]

    def test_stops_using_total_pages_without_has_next(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {"data": [{"patient_id": "P1"}], "pagination": {"totalPages": 2}},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "P2"}], "pagination": {"totalPages": 2}},
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["P1", "P2"]
        assert len(transport.requests) == 2

    def test_server_clamped_per_page_limit_does_not_stop_early(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {"data": [{"patient_id": "P1"}, {"patient_id": "P2"}], "pageSize": 2},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "P3"}], "pageSize": 2},
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=20)
        assert [p["patient_id"] for p in patients] == ["P1", "P2", "P3"]
        assert len(transport.requests) == 2

    def test_raw_count_below_limit_continues_when_expected_total_not_yet_met(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}, "corrupt-row"],
                        "total": 3,
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P2"}, {"patient_id": "P3"}],
                        "total": 3,
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        # Request limit=10: page 1 has raw_count=2 < 10 and 1 corrupt row,
        # but len(seen_ids)=1 < expected_total=3 so pagination must fetch page 2.
        records = client.fetch_all_patients(limit=10)
        assert len(transport.requests) == 2
        assert [r["patient_id"] for r in records if isinstance(r, dict)] == ["P1", "P2", "P3"]

    def test_coerces_string_pagination_fields_and_ignores_unicode_digits(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}],
                        "has_next": "true",
                        "total_pages": "²",
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P2"}],
                        "has_next": "false",
                        "total_pages": "2",
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["P1", "P2"]

    def test_stops_using_total_records_without_has_next_or_total_pages(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}, {"patient_id": "P2"}],
                        "totalRecords": 2,
                    },
                )
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=2)
        assert [p["patient_id"] for p in patients] == ["P1", "P2"]
        assert len(transport.requests) == 1

    def test_preserves_non_dict_entries_and_uses_raw_count_for_pagination(self) -> None:
        transport = FakeTransport(
            [
                _json_response(200, [{"patient_id": "P1"}, "corrupt-entry"]),
                _json_response(200, [{"patient_id": "P2"}]),
            ]
        )
        client = _make_client(transport, sleeps=[])

        records = client.fetch_all_patients(limit=2)
        assert len(transport.requests) == 2
        assert records == [{"patient_id": "P1"}, "corrupt-entry", {"patient_id": "P2"}]

        summary = assess_patients(records)
        assert summary.skipped_records == 1
        assert [a.patient_id for a in summary.assessments] == ["P1", "P2"]

    def test_normalize_patients_page_rejects_non_mapping_and_all_non_dict_lists(self) -> None:
        assert _normalize_patients_page(123) is None
        assert _normalize_patients_page("not-a-page") is None
        assert _normalize_patients_page(["bad", 123]) is None
        assert _normalize_patients_page({"data": ["bad", 123]}) is None
        assert _normalize_patients_page({"data": {"nested": "no-list"}}) is None

    def test_all_non_dict_page_retries_as_malformed_payload(self) -> None:
        transport = FakeTransport(
            [
                _json_response(200, {"data": ["garbage", 123]}),
                _json_response(
                    200,
                    {"data": [{"patient_id": "P1"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=2)

        records = client.fetch_all_patients(limit=5)
        assert [r["patient_id"] for r in records] == ["P1"]
        assert sleeps == [1.0]

    @pytest.mark.parametrize(
        "pagination",
        [
            {"hasNext": True},
            {"totalPages": 3},
            {"total": 10, "hasNext": False},
        ],
    )
    def test_empty_page_while_records_expected_retries_and_raises(
        self,
        pagination: dict[str, Any],
    ) -> None:
        transport = FakeTransport(
            [
                _json_response(200, {"data": [], "pagination": pagination}),
                _json_response(200, {"data": [], "pagination": pagination}),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=1)

        with pytest.raises(ApiError, match="unexpected payload shape"):
            client.fetch_all_patients(limit=5)

        assert len(transport.requests) == 2
        assert sleeps == [1.0]

    def test_flaky_empty_final_page_retries_and_recovers_when_expected_total_known(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}, {"patient_id": "P2"}],
                        "pagination": {"hasNext": True, "totalPages": 2, "total": 3},
                    },
                ),
                # Flaky empty page 2 even with hasNext: False and no total field
                _json_response(200, {"data": [], "pagination": {"hasNext": False}}),
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P3"}],
                        "pagination": {"hasNext": False, "totalPages": 2, "total": 3},
                    },
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=2)

        patients = client.fetch_all_patients(limit=2)
        assert [p["patient_id"] for p in patients] == ["P1", "P2", "P3"]
        assert sleeps == [1.0]

    def test_empty_dataset_with_has_next_false_returns_empty_list(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {"data": [], "pagination": {"hasNext": False, "totalPages": 0, "total": 0}},
                )
            ]
        )
        client = _make_client(transport, sleeps=[])

        assert client.fetch_all_patients(limit=5) == []

    def test_bare_list_terminates_cleanly_on_trailing_empty_page(self) -> None:
        transport = FakeTransport(
            [
                _json_response(200, [{"patient_id": "P1"}, {"patient_id": "P2"}]),
                _json_response(200, []),
            ]
        )
        client = _make_client(transport, sleeps=[])

        assert [p["patient_id"] for p in client.fetch_all_patients(limit=2)] == ["P1", "P2"]

    @pytest.mark.parametrize("bad_total", [0, -1])
    def test_non_positive_total_records_does_not_truncate_pagination(
        self,
        bad_total: int,
    ) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}, {"patient_id": "P2"}],
                        "total": bad_total,
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P3"}],
                        "total": bad_total,
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        patients = client.fetch_all_patients(limit=2)
        assert [p["patient_id"] for p in patients] == ["P1", "P2", "P3"]
        assert len(transport.requests) == 2

    def test_zero_total_pages_with_records_does_not_stop_early(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}],
                        "pagination": {"hasNext": True, "totalPages": 0},
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P2"}],
                        "pagination": {"hasNext": False, "totalPages": 2},
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        records = client.fetch_all_patients(limit=5)
        assert [r["patient_id"] for r in records] == ["P1", "P2"]

    def test_stalled_duplicate_page_while_has_next_true_raises_api_error(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {"data": [{"patient_id": "P1"}], "pagination": {"hasNext": True}},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "P1"}], "pagination": {"hasNext": True}},
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        with pytest.raises(ApiError, match="Pagination stalled"):
            client.fetch_all_patients(limit=5)

    def test_repeating_corrupt_only_pages_trip_stall_detection_on_page_2(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {"data": [{"age": 40}], "pagination": {"hasNext": True}},
                ),
                _json_response(
                    200,
                    {"data": [{"age": 50}], "pagination": {"hasNext": True}},
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        with pytest.raises(ApiError, match="Pagination stalled on page 2"):
            client.fetch_all_patients(limit=5, max_pages=10)

        assert len(transport.requests) == 2

    def test_exceeding_max_pages_raises_api_error(self) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}],
                        "pagination": {"hasNext": True, "totalPages": 3},
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P2"}],
                        "pagination": {"hasNext": True, "totalPages": 3},
                    },
                ),
            ]
        )
        client = _make_client(transport, sleeps=[])

        with pytest.raises(ApiError, match="max_pages"):
            client.fetch_all_patients(limit=1, max_pages=2)

    def test_warns_on_contradictory_pagination_and_incomplete_total(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        transport_early_false = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}],
                        "pagination": {"hasNext": False, "totalPages": 3, "total": 5},
                    },
                )
            ]
        )
        client1 = _make_client(transport_early_false, sleeps=[])
        with caplog.at_level(logging.WARNING):
            records = client1.fetch_all_patients(limit=5)

        assert len(records) == 1
        assert "hasNext=false while page < totalPages (3)" in caplog.text
        assert "fewer than reported total_records=5" in caplog.text

        caplog.clear()
        transport_late_true = FakeTransport(
            [
                _json_response(
                    200,
                    {
                        "data": [{"patient_id": "P1"}],
                        "pagination": {"hasNext": True, "totalPages": 1},
                    },
                )
            ]
        )
        client2 = _make_client(transport_late_true, sleeps=[])
        with caplog.at_level(logging.WARNING):
            records2 = client2.fetch_all_patients(limit=5)

        assert len(records2) == 1
        assert "hasNext=true while page >= totalPages (1)" in caplog.text

    def test_strips_utf8_bom_returned_by_custom_transport(self) -> None:
        bom_body = '\ufeff{"data": [{"patient_id": "P1"}], "pagination": {"hasNext": false}}'
        transport = FakeTransport([HttpResponse(status=200, headers={}, body=bom_body)])
        client = _make_client(transport, sleeps=[])

        assert [p["patient_id"] for p in client.fetch_all_patients(limit=5)] == ["P1"]


class TestRetriesRateLimitingAndPacing:
    @pytest.mark.parametrize(
        ("status", "header_name"),
        [
            (429, "Retry-After"),
            (429, "retry-after"),
            (503, "Retry-After"),
        ],
    )
    def test_retries_429_and_503_using_retry_after_header(
        self,
        status: int,
        header_name: str,
    ) -> None:
        transport = FakeTransport(
            [
                _json_response(
                    status,
                    {"error": "slow down"},
                    headers={header_name: "7"},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps)

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["DEMO001"]
        assert sleeps == [pytest.approx(7.1)]

    def test_retries_429_using_http_date_retry_after_header(self) -> None:
        future_dt = datetime.now(timezone.utc) + timedelta(seconds=10)
        past_dt = datetime.now(timezone.utc) - timedelta(seconds=30)
        naive_future = format_datetime(future_dt, usegmt=False).rsplit(" ", 1)[0]

        transport = FakeTransport(
            [
                _json_response(
                    429,
                    {"error": "limit"},
                    headers={"Retry-After": format_datetime(future_dt, usegmt=True)},
                ),
                _json_response(
                    429,
                    {"error": "limit"},
                    headers={"Retry-After": format_datetime(past_dt, usegmt=True)},
                ),
                _json_response(
                    429,
                    {"error": "limit"},
                    headers={"Retry-After": naive_future},
                ),
                _json_response(
                    429,
                    {"error": "limit"},
                    headers={"Retry-After": "not-a-valid-date"},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=5)

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["DEMO001"]
        assert len(sleeps) == 4
        assert 5.0 <= sleeps[0] <= 12.0
        assert sleeps[1] == pytest.approx(0.1)
        assert 5.0 <= sleeps[2] <= 12.0
        assert sleeps[3] == pytest.approx(8.0)

    def test_retries_429_using_json_body_retry_after_variants_nested_and_fallback(self) -> None:
        assert _parse_retry_after_body("") is None
        assert _parse_retry_after_body("{not-json") is None
        assert _parse_retry_after_body("[1, 2, 3]") is None
        assert _parse_retry_after_body('{"error": {"retry_after": 6}}') == 6.0
        assert _parse_retry_after_body('{"error": {"retry_after": -2}}') is None

        transport = FakeTransport(
            [
                _json_response(429, {"error": "Rate limit", "retry_after": 12}),
                _json_response(429, {"error": "Rate limit", "retryAfter": "9"}),
                _json_response(429, {"error": {"retry_after": 6}}),
                _json_response(429, {"error": "Rate limit", "retry_after": -1}),
                _json_response(429, {"error": "Rate limit", "retry_after": True}),
                _json_response(429, {"error": "Rate limit", "retry_after": "inf"}),
                _json_response(429, {"error": "Rate limit"}),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=8, max_backoff_seconds=16.0)

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["DEMO001"]
        assert sleeps == [
            pytest.approx(12.1),  # attempt 0: body retry_after=12
            pytest.approx(9.1),  # attempt 1: body retryAfter="9"
            pytest.approx(6.1),  # attempt 2: nested error.retry_after=6
            pytest.approx(8.0),  # attempt 3: negative ignored -> exp 2**3
            pytest.approx(16.0),  # attempt 4: bool ignored -> exp 2**4
            pytest.approx(16.0),  # attempt 5: inf ignored -> capped exp
            pytest.approx(16.0),  # attempt 6: absent -> capped exp
        ]

    @pytest.mark.parametrize("bad_header", ["nan", "inf", "-inf", "-5"])
    def test_invalid_or_negative_retry_after_header_falls_back_to_exponential_backoff(
        self,
        bad_header: str,
    ) -> None:
        transport = FakeTransport(
            [
                _json_response(429, {"error": "limit"}, headers={"Retry-After": bad_header}),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=2)

        client.fetch_all_patients(limit=5)
        assert sleeps == [pytest.approx(1.0)]

    def test_compute_backoff_avoids_overflow_for_large_attempts_and_zero_backoff(self) -> None:
        client_nonzero = _make_client(
            FakeTransport([]),
            sleeps=[],
            base_backoff_seconds=1.0,
            max_backoff_seconds=30.0,
        )
        assert client_nonzero._compute_backoff(10_000) == 30.0

        client_zero_base = _make_client(
            FakeTransport([]),
            sleeps=[],
            base_backoff_seconds=0.0,
            max_backoff_seconds=30.0,
        )
        assert client_zero_base._compute_backoff(10_000) == 0.0

        client_zero_max = _make_client(
            FakeTransport([]),
            sleeps=[],
            base_backoff_seconds=1.0,
            max_backoff_seconds=0.0,
        )
        assert client_zero_max._compute_backoff(10_000) == 0.0

    def test_caps_rate_limit_wait_and_exponential_backoff_including_jitter(self) -> None:
        transport = FakeTransport(
            [
                _json_response(429, {"retry_after": 999}),
                _json_response(503, {"error": "unavailable"}),
                _json_response(503, {"error": "unavailable"}),
                _json_response(503, {"error": "unavailable"}),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(
            transport,
            sleeps=sleeps,
            max_retries=5,
            base_backoff_seconds=2.0,
            max_backoff_seconds=5.0,
            max_rate_limit_wait_seconds=20.0,
            jitter_fn=lambda low, high: high,
        )

        client.fetch_all_patients(limit=5)
        assert sleeps[0] == pytest.approx(20.0)
        assert sleeps[1] == pytest.approx(4.5)
        assert sleeps[2] == pytest.approx(5.0)
        assert sleeps[3] == pytest.approx(5.0)

    def test_retries_408_500_502_503_504_and_network_errors_with_exponential_backoff(
        self,
    ) -> None:
        transport = FakeTransport(
            [
                _json_response(408, {"error": "Request timeout"}),
                _json_response(500, {"error": "Internal error"}),
                _json_response(502, {"error": "Bad gateway"}),
                _json_response(503, {"error": "Service unavailable"}),
                _json_response(504, {"error": "Gateway timeout"}),
                TransportError("connection reset"),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=7, max_backoff_seconds=64.0)

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["DEMO001"]
        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0]

    def test_retries_flaky_200_with_malformed_json_or_missing_data_list(self) -> None:
        transport = FakeTransport(
            [
                HttpResponse(status=200, headers={}, body="{truncated json"),
                _json_response(200, {"unexpected": "shape"}),
                _json_response(
                    200,
                    {"data": [{"patient_id": "DEMO001"}], "pagination": {"hasNext": False}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=3)

        patients = client.fetch_all_patients(limit=5)
        assert [p["patient_id"] for p in patients] == ["DEMO001"]
        assert sleeps == [1.0, 2.0]

    def test_does_not_retry_client_errors_like_401_or_403(self) -> None:
        transport = FakeTransport([_json_response(401, {"error": "Invalid API key"})])
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=3)

        with pytest.raises(ApiError) as exc_info:
            client.fetch_all_patients(limit=5)

        assert exc_info.value.status_code == 401
        assert len(transport.requests) == 1
        assert sleeps == []

    def test_raises_after_exhausting_retries_with_scrubbed_body_snippet(self) -> None:
        transport = FakeTransport(
            [
                _json_response(503, {"error": "upstream down for test-key-123"}),
                _json_response(503, {"error": "upstream down for test-key-123"}),
                _json_response(503, {"error": "upstream down for test-key-123"}),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=2)

        with pytest.raises(ApiError) as exc_info:
            client.fetch_all_patients(limit=5)

        assert exc_info.value.status_code == 503
        assert "upstream down" in str(exc_info.value)
        assert "test-key-123" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)
        assert exc_info.value.body is not None
        assert "test-key-123" not in exc_info.value.body
        assert len(transport.requests) == 3
        assert sleeps == [1.0, 2.0]

    def test_request_pacing_respects_min_request_interval_seconds(self) -> None:
        clock = [10.0]
        sleeps: list[float] = []

        def fake_sleep(duration: float) -> None:
            sleeps.append(duration)
            clock[0] += duration

        def fake_monotonic() -> float:
            return clock[0]

        def advance_clock(req_num: int) -> None:
            clock[0] += 0.05 if req_num == 1 else 0.50

        transport = FakeTransport(
            [
                _json_response(
                    200,
                    {"data": [{"patient_id": "P1"}], "pagination": {"hasNext": True}},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "P2"}], "pagination": {"hasNext": True}},
                ),
                _json_response(
                    200,
                    {"data": [{"patient_id": "P3"}], "pagination": {"hasNext": False}},
                ),
            ],
            on_request=advance_clock,
        )

        client = DemoMedClient(
            api_key="test-key-123",
            base_url="https://example.test/api",
            transport=transport,
            min_request_interval_seconds=0.25,
            sleep_fn=fake_sleep,
            jitter_fn=lambda low, high: low,
            monotonic_fn=fake_monotonic,
        )

        patients = client.fetch_all_patients(limit=1)
        assert [p["patient_id"] for p in patients] == ["P1", "P2", "P3"]
        assert sleeps == [pytest.approx(0.20)]


class TestClientValidation:
    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"api_key": ""}, "api_key"),
            ({"api_key": "   "}, "api_key"),
            ({"api_key": "secret\r\nX-Injected: 1"}, "api_key"),
            ({"api_key": "secret\n"}, "api_key"),
            ({"api_key": "secret\x00key"}, "api_key"),
            ({"api_key": "k", "base_url": ""}, "base_url"),
            ({"api_key": "k", "base_url": "file:///etc/passwd"}, "base_url"),
            ({"api_key": "k", "base_url": "https://"}, "base_url"),
            ({"api_key": "k", "base_url": "https://example.test:notaport/api"}, "base_url"),
            ({"api_key": "k", "base_url": "https://example.test:99999/api"}, "base_url"),
            ({"api_key": "k", "base_url": "https://example.test:0/api"}, "base_url"),
            ({"api_key": "k", "base_url": "https://example.test:/api"}, "base_url"),
            ({"api_key": "k", "base_url": "https://example.test/my api"}, "base_url"),
            ({"api_key": "k", "base_url": "https://example.test/api\r\n"}, "base_url"),
            ({"api_key": "k", "base_url": "https://user:secret@example.test/api"}, "credentials"),
            ({"api_key": "k", "base_url": "https://example.test\\evil/api"}, "backslashes"),
            ({"api_key": "k", "base_url": "https://example.test/caf\u00e9"}, "printable ASCII"),
            ({"api_key": "k", "max_retries": -1}, "max_retries"),
            ({"api_key": "k", "max_retries": True}, "max_retries"),
            ({"api_key": "k", "timeout_seconds": 0}, "timeout_seconds"),
            ({"api_key": "k", "timeout_seconds": float("nan")}, "timeout_seconds"),
            ({"api_key": "k", "timeout_seconds": True}, "timeout_seconds"),
            ({"api_key": "k", "base_backoff_seconds": -0.5}, "base_backoff_seconds"),
            ({"api_key": "k", "base_backoff_seconds": False}, "base_backoff_seconds"),
            ({"api_key": "k", "max_backoff_seconds": -1.0}, "max_backoff_seconds"),
            ({"api_key": "k", "max_rate_limit_wait_seconds": -1.0}, "max_rate_limit_wait_seconds"),
            (
                {"api_key": "k", "min_request_interval_seconds": -0.1},
                "min_request_interval_seconds",
            ),
        ],
    )
    def test_constructor_validates_arguments(self, kwargs: dict[str, Any], match: str) -> None:
        with pytest.raises(ValueError, match=match) as exc_info:
            DemoMedClient(**kwargs)
        assert "secret" not in str(exc_info.value)

    def test_fetch_methods_validate_pagination_arguments(self) -> None:
        client = _make_client(FakeTransport([]), sleeps=[])

        with pytest.raises(ValueError, match="page"):
            client.fetch_patients_page(page=0, limit=5)
        with pytest.raises(ValueError, match="page"):
            client.fetch_patients_page(page=True, limit=5)
        with pytest.raises(ValueError, match="limit"):
            client.fetch_patients_page(page=1, limit=0)
        with pytest.raises(ValueError, match="limit"):
            client.fetch_patients_page(page=1, limit=True)
        with pytest.raises(ValueError, match="limit"):
            client.fetch_patients_page(page=1, limit=21)
        with pytest.raises(ValueError, match="max_pages"):
            client.fetch_all_patients(limit=5, max_pages=0)
        with pytest.raises(ValueError, match="max_pages"):
            client.fetch_all_patients(limit=5, max_pages=True)
        with pytest.raises(ValueError, match="limit"):
            client.fetch_all_patients(limit=25)
        with pytest.raises(ValueError, match="limit"):
            client.fetch_all_patients(limit=True)


class TestSubmissionQuotaProtection:
    def test_submit_assessment_sends_expected_headers_and_retries_429_502_503(self) -> None:
        transport = FakeTransport(
            [
                _json_response(429, {"error": "Rate limit", "retry_after": 3}),
                _json_response(502, {"error": "Bad gateway"}),
                _json_response(503, {"error": "Unavailable"}),
                _json_response(
                    200,
                    {"success": True, "results": {"percentage": 100, "status": "PASS"}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=4)
        alerts = AlertLists(
            high_risk_patients=["DEMO002"],
            fever_patients=["DEMO005"],
            data_quality_issues=["DEMO004"],
        )

        result = client.submit_assessment(alerts)

        assert result.status_code == 200
        assert result.raw_response["results"]["percentage"] == 100
        assert len(transport.requests) == 4
        req = transport.requests[-1]
        assert req.method == "POST"
        assert req.url == "https://example.test/api/submit-assessment"
        assert req.headers["x-api-key"] == "test-key-123"
        assert req.headers["Content-Type"] == "application/json"
        assert req.body is not None
        assert json.loads(req.body.decode("utf-8")) == {
            "high_risk_patients": ["DEMO002"],
            "fever_patients": ["DEMO005"],
            "data_quality_issues": ["DEMO004"],
        }
        assert sleeps == [pytest.approx(3.1), 2.0, 4.0]

    @pytest.mark.parametrize("status", [400, 401, 403, 408, 500, 504])
    def test_submit_assessment_does_not_retry_non_retryable_or_ambiguous_statuses(
        self,
        status: int,
    ) -> None:
        transport = FakeTransport([_json_response(status, {"error": "do not retry"})])
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=3)

        with pytest.raises(ApiError) as exc_info:
            client.submit_assessment(AlertLists([], [], []))

        assert exc_info.value.status_code == status
        assert len(transport.requests) == 1
        assert sleeps == []

    def test_submit_assessment_does_not_retry_transport_error(self) -> None:
        transport = FakeTransport([TransportError("read timed out after POST")])
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=3)

        with pytest.raises(ApiError, match="1 attempt"):
            client.submit_assessment(AlertLists(["DEMO001"], [], []))

        assert len(transport.requests) == 1
        assert sleeps == []

    @pytest.mark.parametrize("body", ["{truncated", '["not", "a", "mapping"]'])
    def test_submit_assessment_does_not_retry_invalid_or_non_mapping_2xx(self, body: str) -> None:
        transport = FakeTransport([HttpResponse(status=200, headers={}, body=body)])
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=3)

        with pytest.raises(ApiError) as exc_info:
            client.submit_assessment(AlertLists(["DEMO001"], [], []))

        assert exc_info.value.status_code == 200
        assert len(transport.requests) == 1
        assert sleeps == []


class TestEndToEndMockedPipeline:
    def test_full_pipeline_fetch_assess_submit_across_messy_pages(self) -> None:
        transport = FakeTransport(
            [
                _json_response(502, {"error": "Bad gateway"}),
                _json_response(
                    200,
                    {
                        "data": [
                            {
                                "patient_id": "DEMO001",
                                "blood_pressure": "125/90",
                                "temperature": 98.6,
                                "age": 66,
                            },
                            {
                                "patient_id": "DEMO002",
                                "blood_pressure": "145/95",
                                "temperature": 101.2,
                                "age": "unknown",
                            },
                        ],
                        "pagination": {"page": 1, "limit": 2, "totalPages": 3, "hasNext": True},
                    },
                ),
                _json_response(429, {"error": "Rate limit", "retry_after": 5}),
                HttpResponse(status=200, headers={}, body="{broken"),
                _json_response(
                    200,
                    {
                        "data": None,
                        "patients": [
                            {
                                "patient_id": "DEMO002",
                                "blood_pressure": "145/95",
                                "temperature": 101.2,
                                "age": "unknown",
                            },
                            "corrupt-non-dict-row",
                            {
                                "patient_id": "DEMO003",
                                "blood_pressure": "118/76",
                                "temperature": 99.6,
                                "age": 35,
                            },
                        ],
                        "meta": {"has_next": True, "total_pages": 3},
                    },
                ),
                _json_response(
                    200,
                    {
                        "data": {
                            "records": [
                                {
                                    "patient_id": "DEMO004",
                                    "blood_pressure": "150/",
                                    "temperature": 98.4,
                                    "age": 42,
                                },
                                {
                                    "patient_id": "DEMO005",
                                    "blood_pressure": "115/75",
                                    "temperature": 98.6,
                                    "age": 30,
                                },
                            ],
                            "pagination": {"hasNext": False, "totalPages": 3},
                        }
                    },
                ),
                _json_response(
                    200,
                    {"success": True, "results": {"percentage": 100, "status": "PASS"}},
                ),
            ]
        )
        sleeps: list[float] = []
        client = _make_client(transport, sleeps=sleeps, max_retries=4)

        raw_patients = client.fetch_all_patients(limit=2, deduplicate=False)
        summary = assess_patients(raw_patients)
        submission = client.submit_assessment(summary.alerts)

        assert len(summary.assessments) == 5
        assert summary.skipped_records == 1
        assert summary.duplicate_records == 1
        assert submission.status_code == 200
        assert submission.raw_response["results"]["status"] == "PASS"

        post_req = transport.requests[-1]
        assert post_req.method == "POST"
        assert post_req.url == "https://example.test/api/submit-assessment"
        assert post_req.body is not None
        assert json.loads(post_req.body.decode("utf-8")) == {
            "high_risk_patients": ["DEMO001", "DEMO002"],
            "fever_patients": ["DEMO002", "DEMO003"],
            "data_quality_issues": ["DEMO002", "DEMO004"],
        }
        assert sleeps == [1.0, pytest.approx(5.1), 2.0]
