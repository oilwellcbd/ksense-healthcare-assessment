# DemoMed Healthcare API Assessment

Python (`>= 3.10`) integration client and deterministic patient risk-scoring engine for the DemoMed Healthcare API. Zero third-party runtime dependencies -- pure Python standard library in `src/`, with `pytest`, `ruff`, and `mypy` reserved strictly for offline dev checks. One rule drives the whole codebase: exact deterministic math, zero guessing, and never silently dropping records or burning submission quota.

### Live Submission Result (Attempt 1 of 3)

| Metric | Result |
|---|---|
| **Overall Score** | **100 / 100 (PASS)** |
| High-Risk Patients (`total_score >= 4`) | **20 / 20** |
| Fever Patients (`temperature >= 99.6°F`) | **9 / 9** |
| Data Quality Issues (invalid/missing BP, temp, or age) | **8 / 8** |
| Remaining Submission Attempts | **2 of 3** |

Dry-run mode is the default so nobody accidentally spends a submission attempt while inspecting patient data or testing local edits.

---

## Quick Start & Setup

### 1. Configure Environment Variables

Copy `.env.example` to `.env` (`.env` is git-ignored) and replace `your_api_key_here` with your real API key:

**macOS / Linux:**
```bash
cp .env.example .env
```

**Windows (PowerShell):**
```powershell
Copy-Item .env.example .env
```

`.env` format:
```dotenv
KSENSE_API_KEY=your_api_key_here
KSENSE_BASE_URL=https://assessment.ksensetech.com/api
```

- `KSENSE_API_KEY` (required): sent strictly via the `x-api-key` HTTP header (never in query strings, tracebacks, or logs). Control and non-printable-ASCII characters are rejected without echoing the secret.
- `KSENSE_BASE_URL` (optional): defaults to `https://assessment.ksensetech.com/api`. Blank values fall back to the default. Rejects non-`http`/`https` schemes, embedded credentials (`user:pass@host`), invalid or out-of-range ports (`1-65535`), backslashes, query/fragment components, whitespace, control characters, and non-ASCII characters.
- `KSENSE_MAX_RETRIES` (optional): overrides the default retry cap (`6`; must be `>= 0`). Overridden by CLI `--max-retries`.
- `KSENSE_TIMEOUT_SECONDS` (optional): overrides the default per-request timeout (`15.0` seconds; must be finite and `> 0`). Overridden by CLI `--timeout`.
- **Precedence:** Existing shell environment variables always override `.env`. The built-in `.env` parser handles Windows UTF-8 BOMs (`utf-8-sig`), optional `export ` prefixes, single/double quotes, and unquoted inline `#` comments, and fails cleanly with exit code `2` if `--env-file` points to a directory or unreadable file.

### 2. Install & Verify

#### Option A: Using `uv` (Recommended)

`pyproject.toml` declares `pytest`, `ruff`, and `mypy` under PEP 735 `[dependency-groups] dev` alongside a cross-platform `uv.lock`, so bare `uv` commands work out of the box on macOS, Linux, and Windows:

```bash
uv sync --locked
uv run pytest
uv run ksense-assessment --details
```

#### Option B: Using `pip` + `venv`

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest
ksense-assessment --details
```

**Windows (PowerShell):**
```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
pytest
ksense-assessment --details
```

> Keep the quotes around `".[dev]"` in `zsh` and PowerShell so the brackets are not treated as glob or array syntax.

---

## CLI & Library Usage

### CLI

Both `ksense-assessment` (installed console script) and `python -m ksense_assessment` run the exact same entry point. **Dry-run is the default** -- nothing is `POST`ed unless you explicitly pass `--submit`.

```bash
# Safe dry-run (default limit=20, human-readable alert summary)
ksense-assessment

# Dry-run with per-patient score, category, flag, and data-quality breakdown
ksense-assessment --details

# Machine-readable JSON on stdout (logs stay strictly on stderr)
ksense-assessment --json
ksense-assessment --json --details

# Custom page size (1-20), custom env file, INFO pagination progress on stderr
ksense-assessment --limit 10 --env-file .env --verbose

# Override retry/timeout/page ceilings or print package version
ksense-assessment --max-retries 4 --timeout 10 --max-pages 50
ksense-assessment --version

# Live submission (WARNING: counts against the 3-attempt quota)
ksense-assessment --submit
```

#### CLI Flags

| Flag | Default | Behavior |
|---|---|---|
| `--details` | off | Include per-patient BP/temp/age scores, flags, and issue reasons (works in both text and `--json` output). |
| `--json` | off | Emit structured JSON (`total_patients`, `skipped_records`, `duplicate_records`, `payload`, plus `details` when `--details` is set and `submission` when `--submit` is set) to `stdout`. |
| `--limit N` | `20` | Patients requested per page (`1-20`). |
| `--env-file PATH` | `.env` | Path to optional `.env` file loaded without overwriting shell variables. |
| `--max-retries N` | `6` | Override retry cap per request (also configurable via `KSENSE_MAX_RETRIES`). |
| `--timeout SECONDS` | `15.0` | Override HTTP timeout in seconds (also configurable via `KSENSE_TIMEOUT_SECONDS`). |
| `--max-pages N` | `100` | Upper bound on pages fetched before raising `ApiError` to prevent runaway loops. |
| `--verbose` | off | Add `INFO`-level pagination and progress logs on `stderr` (retry/rate-limit `WARNING`s always go to `stderr`; `stdout` is never polluted and the API key is never logged). |
| `--allow-partial` | off | Explicit override allowing `--submit` even if total collected records (`assessments + skipped_records + duplicate_records`) are short of the API's reported `expected_total`. |
| `--submit` | off | `POST` computed alert lists to `/api/submit-assessment`. **Quota guards:** refuses to submit if zero patients were assessed or if the crawl came back short of `expected_total` (unless `--allow-partial` is set). |
| `--version` | n/a | Print package version (`ksense-assessment 1.0.0`) and exit `0`. |

#### Exit Codes

- `0`: clean dry-run, live submission, `--help`/`--version`, or clean `BrokenPipeError`.
- `1`: API failure (`ApiError`, retry exhaustion, deterministic TLS/URL error), empty-dataset `--submit` refusal, or incomplete-dataset `--submit` refusal without `--allow-partial`.
- `2`: configuration or input error (missing/invalid `KSENSE_API_KEY`, invalid `KSENSE_BASE_URL`, invalid `--limit`/`--max-retries`/`--timeout`/`--max-pages`, unreadable or directory `.env`, or invalid CLI args).
- `130`: interrupted via `KeyboardInterrupt` (Ctrl+C).

### Library Usage

```python
from ksense_assessment import DemoMedClient, assess_patients, load_settings

settings = load_settings(page_limit=20)
client = DemoMedClient(
    api_key=settings.api_key,
    base_url=settings.base_url,
    max_retries=settings.max_retries,
    timeout_seconds=settings.timeout_seconds,
)

raw_patients = client.fetch_all_patients(limit=settings.page_limit, deduplicate=False)
summary = assess_patients(raw_patients)
payload = summary.alerts.to_payload()

# Only when ready to spend one of the 3 submission attempts:
# result = client.submit_assessment(summary.alerts)
```

---

## Architecture & Engineering Tradeoffs

### Module Map (`src/ksense_assessment/`)

| Module | Responsibility |
|---|---|
| `config.py` | Validated `Settings` dataclass (`__post_init__` + `api_key` hidden via `field(repr=False)`), UTF-8 BOM-safe `.env` loader, strict `validate_api_key` and `validate_base_url`. |
| `models.py` | Single source of truth for all scoring/alert thresholds plus frozen dataclasses (`FieldScore`, `PatientAssessment`, `AlertLists`, `RiskSummary`, `SubmissionResult`). |
| `scoring.py` | Pure, deterministic Blood Pressure, Temperature, and Age parsers/scorers, plus `assess_patient` and `assess_patients` with deduplication, conflict logging, and skipped/duplicate accounting. |
| `client.py` | `DemoMedClient`, `HttpTransport` protocol, stdlib `UrllibTransport` (with `_NoRedirectHandler`, `HTTPException` wrapping, `gzip`/`deflate` decompression, UTF-8 BOM stripping, and 10 MiB response cap), `PatientsPage`, `ApiError`, and `TransportError`. |
| `cli.py` / `__main__.py` | Dry-run-first CLI, completeness/quota guards, explicit `stderr` logger configuration, text/JSON output formatters, and exit-code mapping. |
| `py.typed` | PEP 561 typed-package marker (explicitly bundled via `[tool.setuptools.package-data]`). |

### Key Tradeoffs

1. **Zero third-party runtime dependencies (`urllib.request` + built-in `.env` loader vs `requests`/`python-dotenv`):** Zero dependency drift, zero supply-chain bloat, and immediate execution on any Python `3.10+` machine. The tradeoff is owning `UrllibTransport` and the `.env` parser directly, so both carry strict unit and loopback socket tests (`IncompleteRead`, `HTTPError` cleanup, redirect blocking, `gzip`/`deflate`, UTF-8 BOMs, 10 MiB read cap, `export ` lines, inline `#` comments).
2. **Injectable `HttpTransport` and timing hooks:** `DemoMedClient` accepts an `HttpTransport` protocol plus `sleep_fn`, `jitter_fn`, and `monotonic_fn`. Every retry, backoff cap, `Retry-After` wait, pacing interval, flaky `200`, and pagination edge case runs deterministically in milliseconds with zero external network I/O.
3. **`Decimal` exact boundary arithmetic + strict ASCII parsing:** Floats convert via `Decimal(str(value))` rather than `Decimal(float)` so IEEE-754 drift (`Decimal(99.6) == 99.599999999999994315...`, which would score `99.6°F` as normal) cannot happen. Anchored ASCII regexes (`\A...\Z`, `[0-9]`) and space/tab-only stripping reject `\r`/`\n` in string vitals, non-ASCII Unicode digits, leading `+`, `"-0"`, underscore literals, scientific strings, and booleans (`isinstance(True, int)` in Python).
4. **Quota-safe `POST` retry policy and fail-fast transport errors:** Idempotent `GET /patients` retries `408`, `429`, `500`, `502`, `503`, `504`, transient `TransportError`, and flaky/malformed `200` payloads; deterministic TLS (`ssl.SSLCertVerificationError`) and `http.client.InvalidURL` errors fail fast with `ApiError`. `Retry-After` is honored on both `429` and `503` (RFC 9110) across HTTP headers (delta-seconds or HTTP-date) and JSON `retry_after`/`retryAfter` (including nested `{"error": {"retry_after": ...}}`), rejecting negative delta-seconds back to exponential backoff and capping shift exponents (`2 ** min(attempt, 60)`) against `OverflowError`. `POST /submit-assessment` retries only `429`, `502`, and `503` -- never `408`, `500`, `504`, `TransportError`, or malformed `2xx` -- because a timeout can happen *after* the backend already recorded the attempt. Automatic redirects are disabled via `_NoRedirectHandler` so `x-api-key` cannot leak cross-host and `POST` cannot downgrade to `GET`.
5. **Defensive multi-envelope pagination with completeness & duplicate guards:** Accepts `data`, `patients`, `items`, `results`, or `records` (picking the first list value, unwrapping nested `data`/`result`/`payload` dicts, or accepting bare lists) and checks `pagination`, `meta`, `paging`, or `pageInfo` (plus `hasMore`/`has_more`, `perPage`/`pageSize`) with top-level fallback. Tracks `expected_total` against unique valid `seen_ids` (not raw/corrupt row count), never stops early on a short page while `len(seen_ids) < expected_total`, retries flaky empty pages when more records are expected, detects stalled or repeating corrupt-only pages, warns on contradictory pagination metadata, and raises `ApiError` on `max_pages` overflow. In `cli.py`, `fetch_all_patients(..., deduplicate=False)` hands all raw records straight to `assess_patients()` so duplicate accounting (`duplicate_records`) and conflicting-vital warnings live in one single source of truth, and `--submit` refuses partial crawls unless `--allow-partial` is set.
6. **Explicit clinical edge-case policy:** Real clinical hypothermia (`96.2°F`, `96.8°F`) and sepsis hypotension (`88/55`) stay valid because the spec sets no physiological lower cutoffs above zero and the live dataset deliberately includes them. Impossible non-positive values (`temperature <= 0°F`, `systolic <= 0`, `diastolic <= 0`, `age < 0`) and malformed inputs score `0` and trigger `data_quality_issues`. Continuous sub-tenth temperatures `(99.5, 99.6)` score `0` (`normal`) and `(100.9, 101.0)` score `1` (`low_fever`), matching `>= 99.6` and `>= 101.0`. Inverted BP readings (`80/120`) stay valid under `max(sys_stage, dia_stage)` so mixed-stage testing stays exact to the spec.

---

## Automated Tests

All tests are **100% offline** -- zero external network calls, zero `.env` file, and zero API key required. The suite uses `pytest` (not `unittest`) and completes in under a second.

```bash
# With uv (works out of the box via [dependency-groups] dev)
uv run pytest

# Or inside an activated venv installed with pip install -e ".[dev]"
pytest
```

### Test Suites Covered

- **`tests/test_scoring.py`:** Every Blood Pressure, Temperature, and Age boundary; all mixed-stage `(Systolic, Diastolic)` combinations verifying higher-risk precedence; `Decimal` precision including sub-tenth boundaries (`99.55`, `100.95`) and direct `Decimal` `NaN`/`sNaN`/`Infinity`; non-positive temperatures (`0`, `-1`, `"-98.6"`), `\r`/`\n` rejection across string vitals, Unicode digits (`"٩٨.٦"`, `"१२०/८०"`), signed strings (`"+45"`, `"+99.6"`, `"-0"`), underscore/scientific strings, booleans, missing vs `null` vs empty fields; multi-list alert overlaps (including triple overlap across all three alert lists), multi-issue deduplication, conflicting/whitespace-padded duplicate `patient_id` accounting (`duplicate_records`), and `models.py` invariants (`to_payload()` copy isolation, `has_fever` consistency).
- **`tests/test_client.py`:** `UrllibTransport` unit and local `127.0.0.1` loopback socket tests (2xx, `HTTPError` cleanup/socket close, real `302` redirect block, real mid-chunk `IncompleteRead`, real `gzip` + UTF-8 BOM, 10 MiB response cap, TLS/`InvalidURL` fail-fast); multi-page pagination, completeness checks (`expected_total` vs unique `seen_ids`, `total <= 0` non-truncation, `raw_count < limit`, empty first/final page retries, repeating corrupt-only stall, `max_pages` overflow, contradictory metadata); alternate/nested envelopes; `429` and `503` `Retry-After` (delta-seconds, negative fallback, HTTP-date, nested JSON `retry_after`, caps, non-finite guards); `408`/`500`/`502`/`503`/`504` backoff (including large-attempt overflow guard) and pacing; flaky `200` malformed JSON retry; `401`/`403` fail-fast; quota-safe `POST` submission (no retry on `408`/`500`/`504`/`TransportError`/malformed `2xx`); `bool` and control-char validation; and a full end-to-end mocked pipeline test (`fetch_all_patients` -> `assess_patients` -> `submit_assessment`).
- **`tests/test_cli.py`:** `.env` parsing (shell override precedence, Windows UTF-8 BOM, `export `, quotes, escapes, inline `#`, directory error); `Settings.__post_init__` and `repr()` secret redaction; `KSENSE_BASE_URL` blank fallback, embedded-credential rejection (without echoing URL), port/whitespace/control/non-ASCII checks; `KSENSE_MAX_RETRIES` / `KSENSE_TIMEOUT_SECONDS` env vars; CLI flags (`--details`, `--json`, `--limit`, `--max-retries`, `--timeout`, `--max-pages`, `--verbose`, `--allow-partial`, `--submit`, `--version`), `__main__.py` invocation, empty-dataset and partial-crawl `--submit` refusals, `KeyboardInterrupt`/`BrokenPipeError`, and exit codes (`0`, `1`, `2`, `130`).

---

## Team Development & Quality Gates

Built so any engineer on Windows, macOS, or Linux can clone, inspect, and ship changes on day one without line-ending fights, broken tooling, or hidden dependencies. Pull requests follow `.github/pull_request_template.md`.

### Code Conventions

- **Runtime policy:** Python `>= 3.10` standard library only in `src/ksense_assessment/` (`dependencies = []` in `pyproject.toml`).
- **Lint (`pyproject.toml`):** `[tool.ruff]` targets `py310`, `line-length = 100`, and rules `E`, `F`, `I`, `UP`, and `B`.
- **Typing (`pyproject.toml`):** `[tool.mypy]` runs `strict = true` and `warn_unreachable = true` targeting `python_version = "3.10"`, backed by PEP 561 `src/ksense_assessment/py.typed` bundled via `[tool.setuptools.package-data]`.
- **Line endings & whitespace:** `.editorconfig` and `.gitattributes` enforce UTF-8, LF line endings (except `.bat`/`.cmd`), trimmed trailing whitespace, 4-space Python indents, and 2-space YAML/TOML/JSON indents.

### Local Pre-PR Checks

Run these before committing or opening a pull request (none of them hit the live API or spend submission quota):

```bash
# 1. Locked uv sync and offline test run (no .env required)
uv sync --locked
uv run pytest

# 2. Editable pip packaging + test verification (mirrors CI)
pip install -e ".[dev]"
pytest

# 3. Static lint & strict type checks
ruff check src tests
mypy src tests

# 4. Secret-hygiene check (confirm .env is ignored and zero keys are staged)
git status --ignored
git diff --cached | grep -E "ak_[A-Za-z0-9_-]+" || echo "Clean: no API keys staged"
```

*(On Windows PowerShell, step 4's diff scan is `git diff --cached | Select-String -Pattern "ak_[A-Za-z0-9_-]+"` -- expect zero output.)*

### CI Matrix

`.github/workflows/ci.yml` runs on pushes to `main` and all pull requests under `permissions: contents: read`, top-level `concurrency` (`cancel-in-progress: true`), `timeout-minutes: 10` per job, and **zero secrets**:

- **`test` (`ubuntu-latest`, Python `3.10` & `3.13`, `fail-fast: false`):** `pip install -e ".[dev]"`, `ruff check src tests`, `mypy src tests`, `pytest`, and CLI smoke checks (`ksense-assessment --help`, `ksense-assessment --version`, `python -m ksense_assessment --help`).
- **`uv-locked` (`ubuntu-latest`):** `uv sync --locked` and `uv run pytest` (proves `uv.lock` never drifts from `pyproject.toml`).
- **`cross-platform` (`macos-latest` & `windows-latest`, Python `3.13`):** `pip install -e ".[dev]"`, `pytest`, and `ksense-assessment --help`.

---

## How I verified this

I did not trust the code on the first green run. Before submitting Attempt 1 -- and again across every hardening pass -- I verified the raw data, live API failure modes, scoring math, and repo hygiene directly:

1. **Cross-page crawl consistency (`limit=5`, `limit=10`, `limit=20`):**
   Pulled the live `/api/patients` dataset three separate times using `limit=5` (10 pages), `limit=10` (5 pages), and `limit=20` (3 pages). All three runs returned the exact same **47 unique patients**: IDs `DEMO001`-`DEMO048` minus `DEMO011`, matching `pagination.total = 47` with zero missing or duplicate IDs.

2. **Full 47-patient hand audit & boundary/trap records:**
   Hand-scored all 47 live patients against the assessment specification and confirmed an exact match with the engine's output (**20 high-risk**, **9 fever**, **8 data quality issues**). Specific records checked individually by hand:
   - **`DEMO001` (`120/80`):** Systolic `120` is Elevated (`1`), while diastolic `80` is Stage 1 (`2`) -> higher-risk rule picks Stage 1 (`2`) rather than Elevated (`1`).
   - **`DEMO007` (`temperature: "TEMP_ERROR"`):** Invalid temperature scores `0` and flags `data_quality_issues`, yet valid BP + age still reaches total `4` -> appears in **both** `high_risk_patients` and `data_quality_issues`.
   - **`DEMO021` (`125/80`, temp `101.5°F`):** Mixed-stage BP resolves to Stage 1 (`2`) via diastolic `80` + High Fever (`2`) -> reaches high-risk (`>= 4`) and appears in **both** `high_risk_patients` and `fever_patients`.
   - **`DEMO035` (`age: null`) vs `DEMO036` (omitted `blood_pressure` key):** Confirmed both an explicit JSON `null` and a completely absent key score `0` and land in `data_quality_issues` with distinct issue diagnostics (`age: null` vs `blood_pressure: missing field`).
   - **`DEMO037` (`age: 39`):** Exact upper boundary of `< 40` (`0` points), confirming no off-by-one `<= 40` drift.
   - **`DEMO038` (`blood_pressure: "88/55"`):** Clinically real hypotension (sepsis case) -- confirmed it stays valid (`0` points, no false data-quality alert), matching real hypothermia records `DEMO006` (`96.2°F`) and `DEMO022` (`96.8°F`).
   - **`DEMO003`, `DEMO010`, `DEMO014`, `DEMO046` (`medications: "n/a"`):** Confirmed that non-vital fields (`medications`, `diagnosis`) are intentionally excluded from `data_quality_issues` -- only Blood Pressure, Temperature, and Age belong in the data-quality surface.

3. **Live `HTTP 502` and `HTTP 429` recovery:**
   During the live `limit=5` crawl, the server returned real `HTTP 502` (`{"error":"Bad gateway"}`) and `HTTP 429` responses (pages 3 and 8). On `429`, the API sent **no `Retry-After` HTTP header** and put `retry_after` inside the JSON body instead (up to `23` seconds). Verified the client parsed the JSON `retry_after`, slept with jitter, retried cleanly, and finished with all 47 patients intact.

4. **Live Attempt 1 submission:**
   Submitted once via `--submit` and received **100/100 (PASS)**: `20/20` high-risk, `9/9` fever, `8/8` data quality issues, leaving **2 of 3 attempts remaining**. Every hardening and verification pass afterward ran strictly offline (`pytest`, `ruff`, `mypy`) plus read-only dry-runs without `--submit`.

5. **Secret-hygiene & clean-room install check:**
   Verified `.env` is ignored by `.gitignore`, `Settings.__repr__` hides `api_key`, zero real keys or `ak_` tokens exist anywhere in tracked files or `uv.lock`, and the full offline test suite passes via both `uv run pytest` and `pip install -e ".[dev]"` + `pytest` with no `.env` present.

### What I would test next with more time

- **Mid-crawl offset-drift chaos soak tests:** Simulate a live paginated API where records shift across page boundaries between page 1 and page 2 (inserts/deletes mid-crawl) plus TCP resets mid-`POST`, verifying alert stability and safe abort behavior.
- **Property-based fuzzing (`hypothesis`):** Generate thousands of arbitrary JSON payloads, numeric types, Unicode strings, and boundary decimals to prove invariants (`0 <= total_score <= 7`, `is_high_risk == (total_score >= 4)`, zero uncaught exceptions on hostile inputs).
- **Local submission receipt guard:** Write a git-ignored SHA-256 receipt of the last submitted payload so accidental repeated `--submit` runs warn before spending another attempt.
- **Structured telemetry hooks:** Optional structured JSON/OpenTelemetry counters (page latency, retry counts, rate-limit sleep totals) if this client were deployed as a recurring scheduled pipeline.

---

## AI usage

I used an AI coding agent (**Antigravity / Gemini**) to accelerate initial package scaffolding, test expansion, multi-pass read-only code audits (scoring spec, API resilience, packaging/security), and documentation drafting.

I never ship generated code on faith -- live traffic captures, hand-scoring all 47 patients, and independent multi-stage audit passes caught **six concrete defect clusters** that were fixed and verified before finalizing:

1. **Live `429` JSON `retry_after` and `502 Bad Gateway` handling:** Initial retry logic assumed standard `Retry-After` headers and focused on `500`/`503`. Capturing live traffic on the `limit=5` crawl showed the API throws `502 Bad Gateway` and returns `429` with **no `Retry-After` header**, embedding `retry_after` in the JSON body instead. Added JSON `retry_after`/`retryAfter` parsing and `502` retries, then re-verified against live crawls and mocked tests.
2. **Non-idempotent `POST /submit-assessment` quota risk:** Initial `_request_json` retried `TransportError`, `504 Gateway Timeout`, and malformed `2xx` responses even on `POST`. An independent client audit flagged that a timeout or `504` after the server already accepted the submission would silently retry and burn the 3-attempt cap. Parameterized `_request_json` to disable `TransportError` and invalid-`2xx` retries on `POST`, restricted `POST_RETRYABLE_STATUSES` to `{429, 502, 503}`, added empty-dataset and partial-crawl `--submit` guards in the CLI, and locked every non-retry path with unit tests.
3. **Uncaught `http.client.IncompleteRead` and `HTTPError` socket leaks in `UrllibTransport`:** Live API responses use `Transfer-Encoding: chunked` with `Connection: close`, where mid-stream drops raise `http.client.IncompleteRead` (`http.client.HTTPException`, which does not inherit from `OSError` or `URLError`). Initial transport missed `HTTPException`, called `exc.read()` outside `try`, and never closed `HTTPError` handles. Caught in the client audit, fixed with `HTTPException` wrapping, `finally: exc.close()`, and `_NoRedirectHandler`, and verified with unit and local loopback socket tests.
4. **Scoring edge cases (`<= 0°F` temperature, non-ASCII `\d` digits, and embedded `\r`/`\n`):** Initial `score_temperature` lacked a lower bound -- allowing `0` and `-10` as valid `"normal"` -- Python 3's `\d` matched non-ASCII digits (`"٩٨.٦"`, `"१२०/८०"`), and `.strip()` silently stripped `\r`/`\n` before regex matching. Caught during scoring audits; switched to strict ASCII anchored regexes (`\A...\Z`, `[0-9]`), rejected `temp <= 0` and `\r`/`\n`, kept real hypothermia (`96.2°F`) and hypotension (`88/55`) valid, and verified all 47 live patients still matched `20 / 9 / 8`.
5. **Broken bare `uv run pytest` in `pyproject.toml`:** Initial packaging put `pytest>=8.0` only under `[project.optional-dependencies] dev`. Running `uv sync --locked --offline --dry-run` during the repo audit caught that bare `uv run pytest` skipped `pytest` unless `--extra dev` was passed. Added PEP 735 `[dependency-groups] dev` alongside `[project.optional-dependencies] dev`, regenerated `uv.lock`, and added a dedicated `uv-locked` CI job so lockfile drift is caught automatically.
6. **Multi-stage deep resilience & completeness audit catches:** A final independent audit surfaced subtle edge cases that ordinary happy-path tests miss: pagination truncation when `total_records <= 0` or `raw_count < limit` while `expected_total` was still unmet, client-side deduplication hiding `duplicate_records` and conflict warnings from `assess_patients()` in the CLI (fixed by passing `deduplicate=False` from `cli.py`), URL userinfo/non-ASCII/port/control-char gaps in `validate_base_url`, and transport resilience gaps for `503 Retry-After`, `gzip`/`deflate`, UTF-8 BOMs, and unbounded response reads (capped at 10 MiB). Every single item was patched and locked in with regression tests.
