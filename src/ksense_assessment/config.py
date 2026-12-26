"""Environment and configuration loading (never hardcode secrets)."""

from __future__ import annotations

import math
import os
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_VERSION = "1.0.0"
DEFAULT_BASE_URL = "https://assessment.ksensetech.com/api"
DEFAULT_PAGE_LIMIT = 20
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RETRIES = 6


def _require_str(name: str, value: object) -> str:
    """Validate that value is a string."""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_int_arg(
    name: str,
    value: object,
    *,
    minimum: int,
    maximum: int | None = None,
) -> int:
    """Validate an integer argument, rejecting booleans and out-of-range values."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    if maximum is not None and not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}, got {value}")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _validate_float_arg(
    name: str,
    value: object,
    *,
    strictly_positive: bool = False,
) -> float:
    """Validate a finite numeric argument, rejecting booleans and non-finite values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if strictly_positive and value <= 0:
        raise ValueError(f"{name} must be > 0, got {value}")
    if not strictly_positive and value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return float(value)


def validate_api_key(api_key: str) -> str:
    """Validate and normalize an API key without echoing its value in errors."""
    raw = _require_str("api_key", api_key)
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw):
        raise ValueError(
            "api_key must contain only printable ASCII characters without control characters"
        )
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("api_key must be non-empty")
    return cleaned


def validate_base_url(base_url: str) -> str:
    """Validate and normalize an HTTP(S) API base URL without echoing credentials."""
    raw = _require_str("base_url", base_url)
    if any(ord(ch) < 0x20 or ord(ch) >= 0x7F for ch in raw):
        raise ValueError(
            "base_url must contain only printable ASCII characters without control characters"
        )

    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("base_url must be non-empty")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("base_url must not contain whitespace")

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError("base_url is not a valid URL") from exc

    if parsed.username is not None or parsed.password is not None:
        raise ValueError("base_url must not contain embedded credentials")

    if "\\" in parsed.netloc:
        raise ValueError(f"base_url host must not contain backslashes, got {base_url!r}")

    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError(
            f"base_url must be a valid http:// or https:// URL with a host, got {base_url!r}"
        )

    if parsed.netloc.endswith(":"):
        raise ValueError(f"base_url contains an empty port: {base_url!r}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"base_url contains an invalid port: {base_url!r}") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"base_url port must be between 1 and 65535, got {port}")

    if parsed.query or parsed.fragment:
        raise ValueError(f"base_url must not contain query or fragment, got {base_url!r}")
    return cleaned.rstrip("/")


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the DemoMed Healthcare API client."""

    api_key: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL
    page_limit: int = DEFAULT_PAGE_LIMIT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES

    def __post_init__(self) -> None:
        object.__setattr__(self, "api_key", validate_api_key(self.api_key))
        object.__setattr__(self, "base_url", validate_base_url(self.base_url))
        object.__setattr__(
            self,
            "page_limit",
            _validate_int_arg("page_limit", self.page_limit, minimum=1, maximum=20),
        )
        object.__setattr__(
            self,
            "timeout_seconds",
            _validate_float_arg(
                "timeout_seconds",
                self.timeout_seconds,
                strictly_positive=True,
            ),
        )
        object.__setattr__(
            self,
            "max_retries",
            _validate_int_arg("max_retries", self.max_retries, minimum=0),
        )


def _parse_dotenv_value(raw_value: str) -> str:
    """Parse a .env value, handling quotes and trailing inline comments."""
    value = raw_value.strip()
    if not value:
        return ""

    if value[0] in ("'", '"'):
        quote = value[0]
        idx = 1
        chars: list[str] = []
        while idx < len(value):
            ch = value[idx]
            if quote == '"' and ch == "\\" and idx + 1 < len(value):
                next_ch = value[idx + 1]
                if next_ch in ('"', "\\"):
                    chars.append(next_ch)
                    idx += 2
                    continue
            if ch == quote:
                trailing = value[idx + 1 :].strip()
                if not trailing or trailing.startswith("#"):
                    return "".join(chars)
                break
            chars.append(ch)
            idx += 1
        return value

    if value.startswith("#"):
        return ""

    for idx, ch in enumerate(value):
        if ch == "#" and idx > 0 and value[idx - 1].isspace():
            return value[:idx].rstrip()
    return value


def _parse_dotenv_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file without mutating os.environ."""
    if path.is_dir():
        raise ValueError(f"env_path must be a file, not a directory: {path}")
    parsed: dict[str, str] = {}
    if not path.is_file():
        return parsed

    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("export ", "export\t")):
            line = line[6:].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        parsed[key] = _parse_dotenv_value(raw_value)
    return parsed


def load_dotenv(env_path: Path | str = ".env") -> dict[str, str]:
    """Load KEY=VALUE pairs from a local .env file without overriding existing env vars.

    Returns only the key-value pairs that were actually added to ``os.environ``.
    """
    parsed = _parse_dotenv_file(Path(env_path))
    loaded: dict[str, str] = {}
    for key, value in parsed.items():
        if key not in os.environ:
            os.environ[key] = value
            loaded[key] = value
    return loaded


def _env_or_file(name: str, file_values: dict[str, str]) -> str:
    """Resolve a variable from os.environ first, falling back to parsed .env values."""
    if name in os.environ:
        return os.environ[name]
    return file_values.get(name, "")


def load_settings(
    *,
    env_path: Path | str | None = ".env",
    page_limit: int | None = None,
    max_retries: int | None = None,
    timeout_seconds: float | None = None,
) -> Settings:
    """Build Settings from environment variables with optional .env fallback."""
    file_values = _parse_dotenv_file(Path(env_path)) if env_path is not None else {}

    raw_api_key = _env_or_file("KSENSE_API_KEY", file_values)
    if not raw_api_key.strip():
        raise ValueError(
            "Missing KSENSE_API_KEY environment variable. "
            "Set it in your environment or in a git-ignored .env file."
        )
    api_key = validate_api_key(raw_api_key)

    raw_base_url = _env_or_file("KSENSE_BASE_URL", file_values)
    base_url = validate_base_url(raw_base_url) if raw_base_url.strip() else DEFAULT_BASE_URL

    resolved_limit = page_limit if page_limit is not None else DEFAULT_PAGE_LIMIT

    if max_retries is not None:
        resolved_retries: int = _validate_int_arg("max_retries", max_retries, minimum=0)
    else:
        raw_retries = _env_or_file("KSENSE_MAX_RETRIES", file_values)
        stripped_retries = raw_retries.strip()
        if stripped_retries:
            if not (stripped_retries.isascii() and stripped_retries.isdigit()):
                raise ValueError(
                    f"KSENSE_MAX_RETRIES must be a non-negative integer, got {raw_retries!r}"
                )
            resolved_retries = int(stripped_retries)
        else:
            resolved_retries = DEFAULT_MAX_RETRIES

    if timeout_seconds is not None:
        resolved_timeout: float = _validate_float_arg(
            "timeout_seconds",
            timeout_seconds,
            strictly_positive=True,
        )
    else:
        raw_timeout = _env_or_file("KSENSE_TIMEOUT_SECONDS", file_values)
        stripped_timeout = raw_timeout.strip()
        if stripped_timeout:
            try:
                parsed_timeout = float(stripped_timeout)
            except ValueError as exc:
                raise ValueError(
                    f"KSENSE_TIMEOUT_SECONDS must be a positive number, got {raw_timeout!r}"
                ) from exc
            resolved_timeout = _validate_float_arg(
                "timeout_seconds",
                parsed_timeout,
                strictly_positive=True,
            )
        else:
            resolved_timeout = DEFAULT_TIMEOUT_SECONDS

    return Settings(
        api_key=api_key,
        base_url=base_url,
        page_limit=resolved_limit,
        timeout_seconds=resolved_timeout,
        max_retries=resolved_retries,
    )
