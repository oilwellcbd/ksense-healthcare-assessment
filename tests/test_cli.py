"""Tests for configuration loading, .env parsing, summary formatting, and CLI workflow."""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest

import ksense_assessment
from ksense_assessment import PatientsPage, TransportError, __version__, cli
from ksense_assessment.client import ApiError
from ksense_assessment.config import DEFAULT_BASE_URL, Settings, load_dotenv, load_settings
from ksense_assessment.models import AlertLists, SubmissionResult
from ksense_assessment.scoring import assess_patients


class TestConfigAndDotenv:
    def test_load_settings_reads_env_file_without_overriding_or_mutating_shell_env(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "KSENSE_API_KEY=from_file_key\nKSENSE_BASE_URL=https://file.test/api/\n",
            encoding="utf-8",
        )
        monkeypatch.delenv("KSENSE_API_KEY", raising=False)
        monkeypatch.setenv("KSENSE_BASE_URL", "https://env.test/api/")
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        settings = load_settings(env_path=env_file, page_limit=10)

        assert settings.api_key == "from_file_key"
        assert settings.base_url == "https://env.test/api"
        assert settings.page_limit == 10
        assert "KSENSE_API_KEY" not in os.environ

    def test_settings_repr_masks_api_key(self) -> None:
        settings = Settings(api_key="super-secret-token-value")
        rendered = repr(settings)
        assert "super-secret-token-value" not in rendered
        assert "base_url=" in rendered

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"api_key": ""}, "api_key"),
            ({"api_key": "bad\nkey"}, "api_key"),
            ({"api_key": "ok", "base_url": "file:///etc/passwd"}, "base_url"),
            ({"api_key": "ok", "page_limit": 0}, "page_limit"),
            ({"api_key": "ok", "page_limit": True}, "page_limit"),
            ({"api_key": "ok", "timeout_seconds": 0.0}, "timeout_seconds"),
            ({"api_key": "ok", "timeout_seconds": float("nan")}, "timeout_seconds"),
            ({"api_key": "ok", "timeout_seconds": True}, "timeout_seconds"),
            ({"api_key": "ok", "max_retries": -1}, "max_retries"),
            ({"api_key": "ok", "max_retries": False}, "max_retries"),
        ],
    )
    def test_settings_post_init_validates_all_fields(
        self,
        kwargs: dict[str, Any],
        match: str,
    ) -> None:
        with pytest.raises(ValueError, match=match):
            Settings(**kwargs)

    def test_dotenv_handles_bom_export_quotes_escapes_comments_and_edge_lines(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_file = tmp_path / ".env"
        content = (
            "\ufeffexport KSENSE_API_KEY='key=with=equals # kept' # trailing comment\n"
            "  # full line comment\n"
            "NO_EQUALS_LINE\n"
            "=missing_key_ignored\n"
            'KSENSE_BASE_URL="https://bom.test/api/" # comment after double quote\n'
            "UNQUOTED_COMMENT=plain_value   # inline comment\n"
            "EXPORT_PREFIX_KEY=keep_me\n"
            "EMPTY_VALUE=\n"
            "EMPTY_WITH_COMMENT=# just a comment\n"
            'ESCAPED_DQ="say \\"hi\\" \\\\ ok"\n'
            'UNCLOSED_QUOTE="not closed\n'
            'TRAILING_AFTER_QUOTE="quoted" extra\n'
        )
        env_file.write_text(content, encoding="utf-8")

        for key in (
            "KSENSE_API_KEY",
            "KSENSE_BASE_URL",
            "KSENSE_MAX_RETRIES",
            "KSENSE_TIMEOUT_SECONDS",
            "UNQUOTED_COMMENT",
            "EXPORT_PREFIX_KEY",
            "EMPTY_VALUE",
            "EMPTY_WITH_COMMENT",
            "ESCAPED_DQ",
            "UNCLOSED_QUOTE",
            "TRAILING_AFTER_QUOTE",
        ):
            monkeypatch.delenv(key, raising=False)

        settings = load_settings(env_path=env_file)
        assert settings.api_key == "key=with=equals # kept"
        assert settings.base_url == "https://bom.test/api"

        loaded = load_dotenv(env_file)
        assert loaded["UNQUOTED_COMMENT"] == "plain_value"
        assert loaded["EXPORT_PREFIX_KEY"] == "keep_me"
        assert loaded["EMPTY_VALUE"] == ""
        assert loaded["EMPTY_WITH_COMMENT"] == ""
        assert loaded["ESCAPED_DQ"] == 'say "hi" \\ ok'
        assert loaded["UNCLOSED_QUOTE"] == '"not closed'
        assert loaded["TRAILING_AFTER_QUOTE"] == '"quoted" extra'

    def test_load_dotenv_and_load_settings_reject_directory_env_path(
        self,
        tmp_path: Path,
    ) -> None:
        with pytest.raises(ValueError, match="directory"):
            load_dotenv(tmp_path)
        with pytest.raises(ValueError, match="directory"):
            load_settings(env_path=tmp_path)

    def test_load_dotenv_only_applies_and_returns_missing_keys(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("ALREADY_SET=from_file\nNEW_VAR=from_file\n", encoding="utf-8")
        monkeypatch.setenv("ALREADY_SET", "from_shell")
        monkeypatch.delenv("NEW_VAR", raising=False)

        loaded = load_dotenv(env_file)

        assert loaded == {"NEW_VAR": "from_file"}
        assert os.environ["ALREADY_SET"] == "from_shell"
        assert os.environ["NEW_VAR"] == "from_file"

    def test_load_settings_env_vars_for_retries_and_timeout_with_kwarg_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.setenv("KSENSE_MAX_RETRIES", "3")
        monkeypatch.setenv("KSENSE_TIMEOUT_SECONDS", "22.5")

        from_env = load_settings(env_path=tmp_path / "missing.env")
        assert from_env.max_retries == 3
        assert from_env.timeout_seconds == 22.5

        overridden = load_settings(
            env_path=tmp_path / "missing.env",
            max_retries=1,
            timeout_seconds=5.0,
        )
        assert overridden.max_retries == 1
        assert overridden.timeout_seconds == 5.0

        monkeypatch.setenv("KSENSE_MAX_RETRIES", "bad")
        with pytest.raises(ValueError, match="KSENSE_MAX_RETRIES"):
            load_settings(env_path=tmp_path / "missing.env")

        monkeypatch.setenv("KSENSE_MAX_RETRIES", "2")
        monkeypatch.setenv("KSENSE_TIMEOUT_SECONDS", "not-a-float")
        with pytest.raises(ValueError, match="KSENSE_TIMEOUT_SECONDS"):
            load_settings(env_path=tmp_path / "missing.env")

        monkeypatch.setenv("KSENSE_TIMEOUT_SECONDS", "0")
        with pytest.raises(ValueError, match="timeout_seconds"):
            load_settings(env_path=tmp_path / "missing.env")

    def test_load_settings_blank_base_url_falls_back_to_default(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.setenv("KSENSE_BASE_URL", "   ")
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        settings = load_settings(env_path=tmp_path / "missing.env")
        assert settings.base_url == DEFAULT_BASE_URL

    @pytest.mark.parametrize(
        "bad_url",
        [
            "file:///etc/passwd",
            "ftp://example.com/api",
            "https://",
            "not-a-url",
            "/",
            "https://example.test/api?foo=bar",
            "https://example.test:notaport/api",
            "https://example.test:99999/api",
            "https://example.test:0/api",
            "https://example.test:/api",
            "https://[::1]:/api",
            "https://example.test/my api",
            "https://example.test/api\r\n",
            "https://example.test/api\nX-Injected: 1",
            "https://example.test\\evil/api",
            "https://example.test/caf\u00e9",
        ],
    )
    def test_load_settings_rejects_invalid_base_url(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        bad_url: str,
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.setenv("KSENSE_BASE_URL", bad_url)

        with pytest.raises(ValueError, match="base_url"):
            load_settings(env_path=tmp_path / "missing.env")

    def test_load_settings_rejects_embedded_credentials_without_echoing_secret(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.setenv("KSENSE_BASE_URL", "https://user:secretpass@example.test/api")

        with pytest.raises(ValueError, match="embedded credentials") as exc_info:
            load_settings(env_path=tmp_path / "missing.env")
        assert "secretpass" not in str(exc_info.value)

    @pytest.mark.parametrize(
        "bad_key",
        [
            "my-secret\r\nX-Injected: 1",
            "my-secret\n",
            "my-secret\x7f",
            "my-secret\tkey",
        ],
    )
    def test_load_settings_rejects_control_chars_in_api_key_without_echoing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        bad_key: str,
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", bad_key)
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)

        with pytest.raises(ValueError, match="api_key") as exc_info:
            load_settings(env_path=tmp_path / "missing.env")
        assert "my-secret" not in str(exc_info.value)

    def test_load_settings_rejects_nul_byte_in_dotenv_api_key_without_echoing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text("KSENSE_API_KEY=my-secret\x00tail\n", encoding="utf-8")
        monkeypatch.delenv("KSENSE_API_KEY", raising=False)
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)

        with pytest.raises(ValueError, match="api_key") as exc_info:
            load_settings(env_path=env_file)
        assert "my-secret" not in str(exc_info.value)

    def test_load_settings_raises_when_api_key_missing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("KSENSE_API_KEY", raising=False)

        with pytest.raises(ValueError, match="KSENSE_API_KEY"):
            load_settings(env_path=tmp_path / "missing.env")

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"page_limit": 0}, "page_limit"),
            ({"page_limit": 25}, "page_limit"),
            ({"page_limit": True}, "page_limit"),
            ({"max_retries": -1}, "max_retries"),
            ({"max_retries": False}, "max_retries"),
            ({"timeout_seconds": 0.0}, "timeout_seconds"),
            ({"timeout_seconds": True}, "timeout_seconds"),
        ],
    )
    def test_load_settings_validates_page_limit_retries_and_timeout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict[str, Any],
        match: str,
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        with pytest.raises(ValueError, match=match):
            load_settings(env_path=tmp_path / "missing.env", **kwargs)


class TestFormatSummaryText:
    def test_format_summary_text_default_and_details(self) -> None:
        summary = assess_patients(
            [
                {
                    "patient_id": "DEMO002",
                    "blood_pressure": "140/90",
                    "temperature": 99.2,
                    "age": 67,
                },
                {
                    "patient_id": "DEMO005",
                    "blood_pressure": "N/A",
                    "temperature": 101.8,
                    "age": 28,
                },
                {
                    "patient_id": "DEMO002",
                    "blood_pressure": "140/90",
                    "temperature": 99.2,
                    "age": 67,
                },
                {"age": 50},
            ]
        )

        compact = cli.format_summary_text(summary, include_details=False)
        assert "Processed 2 patients (skipped: 1, duplicates: 1)" in compact
        assert "High-Risk Patients (1): DEMO002" in compact
        assert "Fever Patients (1): DEMO005" in compact
        assert "Data Quality Issues (1): DEMO005" in compact
        assert "Per-patient breakdown:" not in compact

        detailed = cli.format_summary_text(summary, include_details=True)
        assert "Per-patient breakdown:" in detailed
        assert "DEMO002: total=5" in detailed
        assert "[HIGH_RISK]" in detailed
        assert "DEMO005: total=2" in detailed
        assert "[FEVER, DATA_QUALITY]" in detailed
        assert "issues: blood_pressure:" in detailed


class TestCliWorkflow:
    def test_cli_version_flag(self, capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as exc_info:
            cli.main(["--version"])
        assert exc_info.value.code == 0
        assert __version__ in capsys.readouterr().out

    def test_cli_dry_run_submit_and_duplicate_propagation_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)
        submitted: list[AlertLists] = []
        dedup_flags: list[bool] = []

        class StubClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = 3

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                dedup_flags.append(deduplicate)
                return [
                    {
                        "patient_id": "DEMO002",
                        "blood_pressure": "140/90",
                        "temperature": 99.2,
                        "age": 67,
                    },
                    {
                        "patient_id": "DEMO002",
                        "blood_pressure": "140/90",
                        "temperature": 99.2,
                        "age": 67,
                    },
                    {
                        "patient_id": "DEMO005",
                        "blood_pressure": "N/A",
                        "temperature": 101.8,
                        "age": 28,
                    },
                ]

            def submit_assessment(self, alerts: AlertLists) -> SubmissionResult:
                submitted.append(alerts)
                return SubmissionResult(status_code=200, raw_response={"success": True})

        monkeypatch.setattr(cli, "DemoMedClient", StubClient)

        exit_code = cli.main(["--env-file", str(tmp_path / "none.env"), "--json"])
        assert exit_code == 0
        assert submitted == []
        assert dedup_flags == [False]
        dry_output = json.loads(capsys.readouterr().out)
        assert dry_output["total_patients"] == 2
        assert dry_output["skipped_records"] == 0
        assert dry_output["duplicate_records"] == 1
        assert "details" not in dry_output
        assert dry_output["payload"] == {
            "high_risk_patients": ["DEMO002"],
            "fever_patients": ["DEMO005"],
            "data_quality_issues": ["DEMO005"],
        }
        assert "submission" not in dry_output

        # 2 assessed + 0 skipped + 1 duplicate == expected_total (3) -> submit succeeds
        exit_code = cli.main(["--env-file", str(tmp_path / "none.env"), "--submit", "--json"])
        assert exit_code == 0
        assert len(submitted) == 1
        sub_output = json.loads(capsys.readouterr().out)
        assert sub_output["submission"] == {"success": True}

    def test_cli_json_with_details_and_verbose_keeps_stdout_pure_json(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        class StubClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = None

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                logging.getLogger("ksense_assessment.client").info("fetched page 1")
                return [
                    {
                        "patient_id": "DEMO001",
                        "blood_pressure": "140/90",
                        "temperature": 100.4,
                        "age": 50,
                    }
                ]

        monkeypatch.setattr(cli, "DemoMedClient", StubClient)

        exit_code = cli.main(
            ["--env-file", str(tmp_path / "none.env"), "--json", "--details", "--verbose"]
        )
        assert exit_code == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert "fetched page 1" in captured.err
        assert len(payload["details"]) == 1
        first = payload["details"][0]
        assert first["patient_id"] == "DEMO001"
        assert first["total_score"] == 5
        assert first["is_high_risk"] is True
        assert first["has_fever"] is True
        assert first["has_data_quality_issue"] is False

    def test_cli_text_output_passes_limit_retries_timeout_max_pages_and_submit(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)
        init_kwargs: list[dict[str, Any]] = []
        fetch_calls: list[tuple[int, int, bool]] = []

        class StubClient:
            def __init__(self, **kwargs: Any) -> None:
                init_kwargs.append(kwargs)
                self.last_expected_total: int | None = None

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                fetch_calls.append((limit, max_pages, deduplicate))
                return [
                    {
                        "patient_id": "DEMO001",
                        "blood_pressure": "120/75",
                        "temperature": 98.6,
                        "age": 30,
                    }
                ]

            def submit_assessment(self, alerts: AlertLists) -> SubmissionResult:
                return SubmissionResult(status_code=200, raw_response={"score": 100})

        monkeypatch.setattr(cli, "DemoMedClient", StubClient)

        rc_dry = cli.main(
            [
                "--env-file",
                str(tmp_path / "none.env"),
                "--limit",
                "7",
                "--max-retries",
                "2",
                "--timeout",
                "9.5",
                "--max-pages",
                "12",
                "--details",
                "--verbose",
            ]
        )
        assert rc_dry == 0
        assert init_kwargs[0]["max_retries"] == 2
        assert init_kwargs[0]["timeout_seconds"] == 9.5
        assert fetch_calls == [(7, 12, False)]
        dry_stdout = capsys.readouterr().out
        assert "Processed 1 patients" in dry_stdout
        assert "Per-patient breakdown:" in dry_stdout
        assert "Dry run complete." in dry_stdout

        rc_sub = cli.main(["--env-file", str(tmp_path / "none.env"), "--submit"])
        assert rc_sub == 0
        sub_stdout = capsys.readouterr().out
        assert "Submission response:" in sub_stdout
        assert '"score": 100' in sub_stdout

    def test_cli_refuses_submit_on_empty_or_partial_dataset_unless_allow_partial(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)
        submitted: list[AlertLists] = []

        class EmptyClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = 0

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                return []

            def submit_assessment(self, alerts: AlertLists) -> SubmissionResult:
                submitted.append(alerts)
                return SubmissionResult(status_code=200, raw_response={})

        monkeypatch.setattr(cli, "DemoMedClient", EmptyClient)
        assert cli.main(["--env-file", str(tmp_path / "none.env"), "--submit"]) == 1
        assert submitted == []
        assert "Refusing to submit" in capsys.readouterr().err

        class PartialClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = 10

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                return [
                    {
                        "patient_id": "DEMO001",
                        "blood_pressure": "140/90",
                        "temperature": 98.6,
                        "age": 70,
                    }
                ]

            def submit_assessment(self, alerts: AlertLists) -> SubmissionResult:
                submitted.append(alerts)
                return SubmissionResult(status_code=200, raw_response={"ok": True})

        monkeypatch.setattr(cli, "DemoMedClient", PartialClient)

        rc_blocked = cli.main(["--env-file", str(tmp_path / "none.env"), "--submit"])
        assert rc_blocked == 1
        assert submitted == []
        assert "--allow-partial" in capsys.readouterr().err

        rc_allowed = cli.main(
            ["--env-file", str(tmp_path / "none.env"), "--submit", "--allow-partial"]
        )
        assert rc_allowed == 0
        assert len(submitted) == 1

    def test_cli_returns_exit_code_2_on_config_client_and_env_file_errors(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("KSENSE_API_KEY", raising=False)
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        assert cli.main(["--env-file", str(tmp_path / "missing.env")]) == 2
        assert "Configuration error:" in capsys.readouterr().err

        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        assert cli.main(["--env-file", str(tmp_path / "missing.env"), "--limit", "50"]) == 2
        assert "Configuration error:" in capsys.readouterr().err

        assert cli.main(["--env-file", str(tmp_path / "missing.env"), "--max-pages", "0"]) == 2
        assert "Configuration error:" in capsys.readouterr().err

        assert cli.main(["--env-file", str(tmp_path)]) == 2
        assert "directory" in capsys.readouterr().err

        bad_utf8 = tmp_path / "bad.env"
        bad_utf8.write_bytes(b"\xff\xfe\x00\x80")
        assert cli.main(["--env-file", str(bad_utf8)]) == 2
        assert "Configuration error:" in capsys.readouterr().err

        def _bad_client(**kwargs: Any) -> Any:
            raise ValueError("bad client config")

        monkeypatch.setattr(cli, "DemoMedClient", _bad_client)
        assert cli.main(["--env-file", str(tmp_path / "missing.env")]) == 2
        assert "Configuration error: bad client config" in capsys.readouterr().err

        def _raise_oserror(**kwargs: Any) -> Settings:
            raise OSError("permission denied")

        monkeypatch.setattr(cli, "load_settings", _raise_oserror)
        assert cli.main(["--env-file", str(tmp_path / "missing.env")]) == 2
        assert "Configuration error: permission denied" in capsys.readouterr().err

    def test_cli_exits_2_on_control_char_api_key_without_leaking_secret(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "leak-check-secret\r\nX-Injected: 1")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        rc = cli.main(["--env-file", str(tmp_path / "missing.env")])
        stderr = capsys.readouterr().err
        assert rc == 2
        assert "Configuration error:" in stderr
        assert "leak-check-secret" not in stderr

    def test_cli_handles_api_error_keyboard_interrupt_and_broken_pipe(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("KSENSE_API_KEY", "test-key")
        monkeypatch.delenv("KSENSE_BASE_URL", raising=False)
        monkeypatch.delenv("KSENSE_MAX_RETRIES", raising=False)
        monkeypatch.delenv("KSENSE_TIMEOUT_SECONDS", raising=False)

        class FailingClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = None

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                raise ApiError("upstream failure", status_code=503)

        monkeypatch.setattr(cli, "DemoMedClient", FailingClient)
        assert cli.main(["--env-file", str(tmp_path / "none.env")]) == 1
        assert "API error: upstream failure" in capsys.readouterr().err

        class InterruptClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = None

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                raise KeyboardInterrupt

        monkeypatch.setattr(cli, "DemoMedClient", InterruptClient)
        assert cli.main(["--env-file", str(tmp_path / "none.env")]) == 130
        assert "Interrupted." in capsys.readouterr().err

        class PipeClient:
            def __init__(self, **kwargs: Any) -> None:
                self.last_expected_total: int | None = None

            def fetch_all_patients(
                self,
                *,
                limit: int = 20,
                max_pages: int = 100,
                deduplicate: bool = True,
            ) -> list[dict[str, Any]]:
                raise BrokenPipeError

        monkeypatch.setattr(cli, "DemoMedClient", PipeClient)
        assert cli.main(["--env-file", str(tmp_path / "none.env")]) == 0

    def test_module_entrypoint_executes_main(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["ksense-assessment", "--version"])
        with pytest.raises(SystemExit) as exc_info:
            runpy.run_module("ksense_assessment", run_name="__main__")
        assert exc_info.value.code == 0
        assert __version__ in capsys.readouterr().out


def test_public_package_exports_and_metadata_version() -> None:
    assert __version__ == "1.0.0"
    assert ksense_assessment.__version__ == "1.0.0"
    assert importlib.metadata.version("ksense-assessment") == __version__
    assert PatientsPage is ksense_assessment.PatientsPage
    assert TransportError is ksense_assessment.TransportError
    assert "__version__" in ksense_assessment.__all__
    assert "PatientsPage" in ksense_assessment.__all__
    assert "TransportError" in ksense_assessment.__all__
