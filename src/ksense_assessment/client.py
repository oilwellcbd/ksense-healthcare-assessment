"""Resilient HTTP client for the DemoMed Healthcare API."""

from __future__ import annotations

import gzip
import http.client
import io
import json
import logging
import math
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, TypeVar

from .config import (
    DEFAULT_BASE_URL,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
    PACKAGE_VERSION,
    _validate_float_arg,
    _validate_int_arg,
    validate_api_key,
    validate_base_url,
)
from .models import AlertLists, SubmissionResult

logger = logging.getLogger(__name__)

GET_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
POST_RETRYABLE_STATUSES = frozenset({429, 502, 503})
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
_PATIENT_LIST_KEYS = ("data", "patients", "items", "results", "records")
_PAGINATION_KEYS = ("pagination", "meta", "paging", "pageInfo")
_NESTED_DATA_KEYS = ("data", "result", "payload")

_T = TypeVar("_T")


class ApiError(RuntimeError):
    """Raised when an API request fails permanently or exhausts retries."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class TransportError(OSError):
    """Network/connection/timeout error raised by an HttpTransport."""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response returned by an HttpTransport."""

    status: int
    headers: Mapping[str, str]
    body: str

    def header(self, name: str) -> str | None:
        """Return a response header value using case-insensitive lookup."""
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return None


class HttpTransport(Protocol):
    """Injectable HTTP transport interface for clean unit testing."""

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> HttpResponse:
        """Execute an HTTP request and return an HttpResponse."""
        ...


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic HTTP redirects so credentials are never forwarded cross-host."""

    def http_error_302(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        """Refuse redirects by returning None so HTTPError is raised instead."""
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _is_non_retryable_network_error(exc: BaseException) -> bool:
    """Return True for deterministic URL/TLS failures that should not be retried."""
    if isinstance(exc, (http.client.InvalidURL, ssl.SSLCertVerificationError)):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, BaseException):
            return _is_non_retryable_network_error(reason)
    return False


def _read_bounded(stream: Any, max_bytes: int) -> bytes:
    """Read bytes from an HTTP stream while enforcing an upper byte limit."""
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = max_bytes - total + 1
        chunk = stream.read(remaining)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            raise TransportError("HTTP stream returned non-bytes payload")
        total += len(chunk)
        if total > max_bytes:
            raise TransportError(
                f"Response body exceeded maximum allowed size ({max_bytes} bytes)"
            )
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def _decompress_deflate(raw: bytes, max_bytes: int) -> bytes:
    """Decompress zlib-wrapped or raw deflate payload with an output size cap."""

    def _run(wbits: int) -> bytes:
        decompressor = zlib.decompressobj(wbits)
        data = decompressor.decompress(raw, max_bytes + 1)
        if len(data) > max_bytes or decompressor.unconsumed_tail:
            raise TransportError(
                f"Response body exceeded maximum allowed size ({max_bytes} bytes)"
            )
        tail = decompressor.flush()
        if len(data) + len(tail) > max_bytes:
            raise TransportError(
                f"Response body exceeded maximum allowed size ({max_bytes} bytes)"
            )
        return data + tail

    try:
        return _run(zlib.MAX_WBITS)
    except zlib.error:
        try:
            return _run(-zlib.MAX_WBITS)
        except zlib.error as exc:
            raise TransportError(f"Failed to decompress deflate response body: {exc}") from exc


def _decode_response_body(raw: bytes, headers: Mapping[str, str], max_bytes: int) -> str:
    """Decompress gzip/deflate if present and decode UTF-8 (stripping any BOM)."""
    encoding = ""
    for key, value in headers.items():
        if key.lower() == "content-encoding":
            encoding = value.strip().lower()
            break

    if raw and encoding in ("gzip", "x-gzip"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                raw = _read_bounded(gz, max_bytes)
        except TransportError:
            raise
        except (OSError, EOFError, zlib.error) as exc:
            raise TransportError(f"Failed to decompress gzip response body: {exc}") from exc
    elif raw and encoding == "deflate":
        raw = _decompress_deflate(raw, max_bytes)

    return raw.decode("utf-8-sig", errors="replace")


class UrllibTransport:
    """Standard-library HTTP transport backed by urllib.request."""

    def __init__(
        self,
        opener: urllib.request.OpenerDirector | None = None,
        *,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        self._opener = opener or urllib.request.build_opener(_NoRedirectHandler())
        self.max_response_bytes = _validate_int_arg(
            "max_response_bytes",
            max_response_bytes,
            minimum=1,
        )

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> HttpResponse:
        """Execute an HTTP request via urllib without following redirects."""
        req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                response_headers = dict(resp.headers.items())
                raw_body = _read_bounded(resp, self.max_response_bytes)
                decoded_body = _decode_response_body(
                    raw_body,
                    response_headers,
                    self.max_response_bytes,
                )
                return HttpResponse(
                    status=resp.status,
                    headers=response_headers,
                    body=decoded_body,
                )
        except urllib.error.HTTPError as exc:
            try:
                response_headers = dict(exc.headers.items()) if exc.headers else {}
                error_fp: object = exc.fp
                raw_error = (
                    _read_bounded(exc, self.max_response_bytes)
                    if error_fp is not None
                    else b""
                )
                error_body = _decode_response_body(
                    raw_error,
                    response_headers,
                    self.max_response_bytes,
                )
                return HttpResponse(
                    status=exc.code,
                    headers=response_headers,
                    body=error_body,
                )
            except TransportError:
                raise
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
            ) as read_exc:
                raise TransportError(
                    f"Network error reading HTTP {exc.code} body during "
                    f"{method} {url}: {read_exc}",
                    retryable=not _is_non_retryable_network_error(read_exc),
                ) from read_exc
            finally:
                exc.close()
        except TransportError:
            raise
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
        ) as exc:
            raise TransportError(
                f"Network error during {method} {url}: {exc}",
                retryable=not _is_non_retryable_network_error(exc),
            ) from exc


def _parse_retry_after_header(value: str | None) -> float | None:
    """Parse an HTTP Retry-After header (non-negative delta-seconds or HTTP-date)."""
    if not value:
        return None
    stripped = value.strip()
    try:
        seconds: float | None = float(stripped)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return seconds

    try:
        dt = parsedate_to_datetime(stripped)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta) if math.isfinite(delta) else None
    except (TypeError, ValueError):
        return None


def _extract_non_negative_retry_after(container: Mapping[str, Any]) -> float | None:
    """Extract a finite non-negative retry_after / retryAfter value from a mapping."""
    for key in ("retry_after", "retryAfter"):
        raw = container.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _parse_retry_after_body(body: str) -> float | None:
    """Parse a JSON body retry_after / retryAfter field (top-level or under error)."""
    if not body:
        return None
    try:
        parsed = json.loads(body.lstrip("\ufeff"))
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    direct = _extract_non_negative_retry_after(parsed)
    if direct is not None:
        return direct
    nested_error = parsed.get("error")
    if isinstance(nested_error, Mapping):
        return _extract_non_negative_retry_after(nested_error)
    return None


@dataclass(frozen=True)
class PatientsPage:
    """Normalized page of patient records and pagination metadata."""

    records: list[Any]
    raw_count: int
    has_next: bool | None = None
    total_pages: int | None = None
    total_records: int | None = None
    page_limit: int | None = None


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
    return None


def _coerce_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "true":
            return True
        if lowered == "false":
            return False
    return None


def _lookup_pagination_field(
    sources: Sequence[Mapping[str, Any]],
    keys: tuple[str, ...],
    coerce: Callable[[Any], _T | None],
) -> _T | None:
    for source in sources:
        for key in keys:
            if key in source:
                coerced = coerce(source[key])
                if coerced is not None:
                    return coerced
    return None


def _normalize_patients_page(payload: Any) -> PatientsPage | None:
    """Extract patient records and pagination metadata across inconsistent API shapes.

    Returns None when the payload is malformed (missing patient list, wrong type,
    or a non-empty list containing zero mapping entries) so callers can retry.
    """
    if isinstance(payload, list):
        if payload and not any(isinstance(item, Mapping) for item in payload):
            return None
        return PatientsPage(
            records=list(payload),
            raw_count=len(payload),
            has_next=None,
            total_pages=None,
            total_records=None,
            page_limit=None,
        )

    if not isinstance(payload, Mapping):
        return None

    raw_list: list[Any] | None = None
    nested_container: Mapping[str, Any] | None = None

    for key in _PATIENT_LIST_KEYS:
        candidate = payload.get(key)
        if isinstance(candidate, list):
            raw_list = candidate
            break

    if raw_list is None:
        for container_key in _NESTED_DATA_KEYS:
            container = payload.get(container_key)
            if isinstance(container, Mapping):
                for key in _PATIENT_LIST_KEYS:
                    candidate = container.get(key)
                    if isinstance(candidate, list):
                        raw_list = candidate
                        nested_container = container
                        break
            if raw_list is not None:
                break

    if raw_list is None:
        return None

    if raw_list and not any(isinstance(item, Mapping) for item in raw_list):
        return None

    pagination_sources: list[Mapping[str, Any]] = []
    for pkey in _PAGINATION_KEYS:
        section = payload.get(pkey)
        if isinstance(section, Mapping):
            pagination_sources.append(section)
    if nested_container is not None:
        for pkey in _PAGINATION_KEYS:
            section = nested_container.get(pkey)
            if isinstance(section, Mapping):
                pagination_sources.append(section)
        pagination_sources.append(nested_container)
    pagination_sources.append(payload)

    has_next = _lookup_pagination_field(
        pagination_sources,
        ("hasNext", "has_next", "hasNextPage", "hasMore", "has_more"),
        _coerce_bool,
    )
    total_pages = _lookup_pagination_field(
        pagination_sources,
        ("totalPages", "total_pages"),
        _coerce_int,
    )
    total_records = _lookup_pagination_field(
        pagination_sources,
        ("total", "total_records", "totalRecords", "totalCount"),
        _coerce_int,
    )
    page_limit = _lookup_pagination_field(
        pagination_sources,
        ("limit", "perPage", "per_page", "pageSize", "page_size"),
        _coerce_int,
    )

    return PatientsPage(
        records=list(raw_list),
        raw_count=len(raw_list),
        has_next=has_next,
        total_pages=total_pages,
        total_records=total_records,
        page_limit=page_limit,
    )


class DemoMedClient:
    """API client with retry/backoff, 429/503 pacing, and defensive pagination."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        transport: HttpTransport | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
        max_rate_limit_wait_seconds: float = 65.0,
        min_request_interval_seconds: float = 0.25,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api_key = validate_api_key(api_key)
        self.base_url = validate_base_url(base_url)
        self.transport: HttpTransport = transport or UrllibTransport()
        self.max_retries = _validate_int_arg("max_retries", max_retries, minimum=0)
        self.base_backoff_seconds = _validate_float_arg(
            "base_backoff_seconds",
            base_backoff_seconds,
        )
        self.max_backoff_seconds = _validate_float_arg(
            "max_backoff_seconds",
            max_backoff_seconds,
        )
        self.max_rate_limit_wait_seconds = _validate_float_arg(
            "max_rate_limit_wait_seconds",
            max_rate_limit_wait_seconds,
        )
        self.min_request_interval_seconds = _validate_float_arg(
            "min_request_interval_seconds",
            min_request_interval_seconds,
        )
        self.timeout_seconds = _validate_float_arg(
            "timeout_seconds",
            timeout_seconds,
            strictly_positive=True,
        )
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._monotonic = monotonic_fn
        self._last_request_at: float | None = None
        self.last_expected_total: int | None = None

    def _scrub_secret(self, text: str | None) -> str | None:
        if text is None:
            return None
        return text.replace(self.api_key, "[REDACTED]")

    def _error_snippet(self, body: str | None, limit: int = 300) -> str:
        scrubbed = self._scrub_secret(body)
        if not scrubbed:
            return ""
        return scrubbed[:limit]

    def _pace_request(self) -> None:
        if self.min_request_interval_seconds <= 0 or self._last_request_at is None:
            return
        elapsed = self._monotonic() - self._last_request_at
        remaining = self.min_request_interval_seconds - elapsed
        if remaining > 0:
            self._sleep(remaining)

    def _compute_backoff(self, attempt: int, response: HttpResponse | None = None) -> float:
        if response is not None and response.status in (429, 503):
            retry_after = _parse_retry_after_header(response.header("Retry-After"))
            if retry_after is None:
                retry_after = _parse_retry_after_body(response.body)
            if retry_after is not None:
                wait = retry_after + self._jitter(0.1, 0.5)
                return min(wait, self.max_rate_limit_wait_seconds)

        if self.base_backoff_seconds <= 0 or self.max_backoff_seconds <= 0:
            return 0.0

        exp = min(
            self.base_backoff_seconds * (2 ** min(attempt, 60)),
            self.max_backoff_seconds,
        )
        jitter = self._jitter(0.0, min(0.5, exp * 0.25))
        return min(exp + jitter, self.max_backoff_seconds)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        retryable_statuses: frozenset[int],
        validator: Callable[[Any], bool] | None = None,
        retry_transport_errors: bool = True,
        retry_invalid_2xx: bool = True,
    ) -> tuple[int, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"

        headers: dict[str, str] = {
            "x-api-key": self.api_key,
            "Accept": "application/json",
            "User-Agent": f"ksense-assessment/{PACKAGE_VERSION}",
        }
        encoded_body: bytes | None = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            encoded_body = json.dumps(json_body).encode("utf-8")

        last_error: str = "Unknown error"
        last_status: int | None = None
        last_body: str | None = None

        for attempt in range(self.max_retries + 1):
            self._pace_request()
            self._last_request_at = self._monotonic()

            try:
                response = self.transport.request(
                    method=method,
                    url=url,
                    headers=headers,
                    body=encoded_body,
                    timeout=self.timeout_seconds,
                )
            except TransportError as exc:
                safe_exc = self._scrub_secret(str(exc)) or "transport error"
                last_error = safe_exc
                if retry_transport_errors and exc.retryable and attempt < self.max_retries:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "%s %s failed (%s); retrying in %.2fs (attempt %d/%d)",
                        method,
                        url,
                        safe_exc,
                        delay,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    self._sleep(delay)
                    continue
                attempts_used = attempt + 1
                raise ApiError(
                    f"{method} {url} failed after {attempts_used} attempt(s): {last_error}"
                ) from exc

            last_status = response.status
            safe_body = self._scrub_secret(response.body)
            last_body = safe_body

            if response.status in retryable_statuses:
                last_error = f"HTTP {response.status}"
                if attempt < self.max_retries:
                    delay = self._compute_backoff(attempt, response)
                    logger.warning(
                        "%s %s returned HTTP %d; retrying in %.2fs (attempt %d/%d)",
                        method,
                        url,
                        response.status,
                        delay,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    self._sleep(delay)
                    continue
                snippet = self._error_snippet(response.body)
                detail = f": {snippet}" if snippet else ""
                raise ApiError(
                    f"{method} {url} failed with HTTP {response.status} after "
                    f"{self.max_retries + 1} attempts{detail}",
                    status_code=response.status,
                    body=safe_body,
                )

            if not 200 <= response.status < 300:
                snippet = self._error_snippet(response.body)
                detail = f": {snippet}" if snippet else ""
                raise ApiError(
                    f"{method} {url} returned HTTP {response.status}{detail}",
                    status_code=response.status,
                    body=safe_body,
                )

            try:
                parsed = json.loads(response.body.lstrip("\ufeff"))
            except json.JSONDecodeError as exc:
                last_error = f"Invalid JSON response: {exc}"
                if retry_invalid_2xx and attempt < self.max_retries:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "%s %s returned invalid JSON; retrying in %.2fs (attempt %d/%d)",
                        method,
                        url,
                        delay,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    self._sleep(delay)
                    continue
                snippet = self._error_snippet(response.body)
                detail = f": {snippet}" if snippet else ""
                raise ApiError(
                    f"{method} {url} returned invalid JSON after "
                    f"{attempt + 1} attempt(s){detail}",
                    status_code=response.status,
                    body=safe_body,
                ) from exc

            if validator is not None and not validator(parsed):
                last_error = "Unexpected response shape"
                if retry_invalid_2xx and attempt < self.max_retries:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "%s %s returned unexpected payload shape; retrying in %.2fs "
                        "(attempt %d/%d)",
                        method,
                        url,
                        delay,
                        attempt + 1,
                        self.max_retries + 1,
                    )
                    self._sleep(delay)
                    continue
                snippet = self._error_snippet(response.body)
                detail = f": {snippet}" if snippet else ""
                raise ApiError(
                    f"{method} {url} returned unexpected payload shape after "
                    f"{attempt + 1} attempt(s){detail}",
                    status_code=response.status,
                    body=safe_body,
                )

            return response.status, parsed

        raise ApiError(
            f"{method} {url} failed: {last_error}",
            status_code=last_status,
            body=last_body,
        )

    def fetch_patients_page(
        self,
        page: int = 1,
        limit: int = 20,
        *,
        expect_non_empty: bool = False,
    ) -> PatientsPage:
        """Fetch and normalize a single page of patients."""
        _validate_int_arg("page", page, minimum=1)
        _validate_int_arg("limit", limit, minimum=1, maximum=20)

        def _is_valid_page(payload: Any) -> bool:
            normalized = _normalize_patients_page(payload)
            if normalized is None:
                return False
            if normalized.raw_count == 0 and (
                expect_non_empty
                or normalized.has_next is True
                or (
                    normalized.total_pages is not None
                    and normalized.total_pages > 0
                    and page < normalized.total_pages
                )
                or (normalized.total_records is not None and normalized.total_records > 0)
            ):
                return False
            return True

        _, payload = self._request_json(
            "GET",
            "/patients",
            params={"page": page, "limit": limit},
            retryable_statuses=GET_RETRYABLE_STATUSES,
            validator=_is_valid_page,
        )
        normalized = _normalize_patients_page(payload)
        if normalized is None:  # pragma: no cover - guarded by validator
            raise ApiError("Failed to normalize patient page payload")
        return normalized

    def fetch_all_patients(
        self,
        *,
        limit: int = 20,
        max_pages: int = 100,
        deduplicate: bool = True,
    ) -> list[Any]:
        """Paginate through GET /patients until all patient records are collected."""
        _validate_int_arg("max_pages", max_pages, minimum=1)
        _validate_int_arg("limit", limit, minimum=1, maximum=20)

        all_records: list[Any] = []
        seen_ids: set[str] = set()
        expected_total: int | None = None
        expected_total_pages: int | None = None
        self.last_expected_total = None
        consecutive_zero_valid_pages = 0
        completed = False
        page = 1

        while page <= max_pages:
            expect_non_empty = (
                (expected_total is not None and len(seen_ids) < expected_total)
                or (expected_total_pages is not None and page <= expected_total_pages)
            )
            normalized = self.fetch_patients_page(
                page=page,
                limit=limit,
                expect_non_empty=expect_non_empty,
            )
            if normalized.total_records is not None and normalized.total_records > 0:
                expected_total = normalized.total_records
                self.last_expected_total = expected_total
            if normalized.total_pages is not None and normalized.total_pages > 0:
                expected_total_pages = normalized.total_pages

            new_valid_ids_on_page = 0
            new_records_on_page = 0
            for record in normalized.records:
                if isinstance(record, Mapping):
                    raw_id = record.get("patient_id")
                    if isinstance(raw_id, str) and raw_id.strip():
                        pid = raw_id.strip()
                        if pid in seen_ids:
                            if deduplicate:
                                logger.warning(
                                    "Duplicate patient_id %s on page %d skipped by client",
                                    pid,
                                    page,
                                )
                                continue
                        else:
                            seen_ids.add(pid)
                            new_valid_ids_on_page += 1
                else:
                    logger.warning(
                        "Preserving non-mapping record on page %d for downstream accounting: %r",
                        page,
                        record,
                    )
                all_records.append(record)
                new_records_on_page += 1

            logger.info(
                "Fetched page %d (limit=%d): %d raw records (%d new unique IDs, "
                "%d appended, %d unique total)",
                page,
                limit,
                normalized.raw_count,
                new_valid_ids_on_page,
                new_records_on_page,
                len(seen_ids),
            )

            effective_total_pages = (
                normalized.total_pages
                if normalized.total_pages is not None and normalized.total_pages > 0
                else expected_total_pages
            )
            effective_limit = (
                normalized.page_limit
                if normalized.page_limit is not None and normalized.page_limit > 0
                else limit
            )

            if effective_total_pages is not None:
                if normalized.has_next is False and page < effective_total_pages:
                    logger.warning(
                        "Contradictory pagination on page %d: hasNext=false while "
                        "page < totalPages (%d)",
                        page,
                        effective_total_pages,
                    )
                elif normalized.has_next is True and page >= effective_total_pages:
                    logger.warning(
                        "Contradictory pagination on page %d: hasNext=true while "
                        "page >= totalPages (%d)",
                        page,
                        effective_total_pages,
                    )

            more_pages_expected = (
                normalized.has_next is True
                or (effective_total_pages is not None and page < effective_total_pages)
                or (expected_total is not None and len(seen_ids) < expected_total)
            )

            if normalized.has_next is False:
                completed = True
                break
            if effective_total_pages is not None and page >= effective_total_pages:
                completed = True
                break
            if normalized.raw_count == 0:
                completed = True
                break
            if new_valid_ids_on_page == 0:
                consecutive_zero_valid_pages += 1
                if more_pages_expected:
                    if seen_ids or consecutive_zero_valid_pages >= 2:
                        raise ApiError(
                            f"Pagination stalled on page {page}: "
                            "0 new valid patient IDs while more pages remain"
                        )
                else:
                    completed = True
                    break
            else:
                consecutive_zero_valid_pages = 0

            if normalized.has_next is None and effective_total_pages is None:
                if expected_total is not None:
                    if len(seen_ids) >= expected_total:
                        completed = True
                        break
                elif normalized.raw_count < effective_limit:
                    completed = True
                    break

            page += 1

        if not completed:
            raise ApiError(
                f"Pagination exceeded max_pages ({max_pages}) before reaching the final page"
            )

        if expected_total is not None and len(seen_ids) < expected_total:
            logger.warning(
                "Collected %d unique patients, fewer than reported total_records=%d",
                len(seen_ids),
                expected_total,
            )

        return all_records

    def submit_assessment(self, alerts: AlertLists) -> SubmissionResult:
        """Submit alert lists to POST /submit-assessment without retrying ambiguous outcomes."""
        status, parsed = self._request_json(
            "POST",
            "/submit-assessment",
            json_body=alerts.to_payload(),
            retryable_statuses=POST_RETRYABLE_STATUSES,
            validator=lambda p: isinstance(p, Mapping),
            retry_transport_errors=False,
            retry_invalid_2xx=False,
        )
        return SubmissionResult(status_code=status, raw_response=dict(parsed))
