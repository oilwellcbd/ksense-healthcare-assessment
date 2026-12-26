"""Command-line interface for fetching, scoring, inspecting, and submitting patient alerts."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from typing import TextIO

from .client import ApiError, DemoMedClient
from .config import DEFAULT_PAGE_LIMIT, PACKAGE_VERSION, load_settings
from .models import RiskSummary
from .scoring import assess_patients


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for ksense-assessment."""
    parser = argparse.ArgumentParser(
        prog="ksense-assessment",
        description=(
            "Fetch patients from the DemoMed Healthcare API, compute risk scores, "
            "and optionally submit."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {PACKAGE_VERSION}",
    )
    parser.add_argument(
        "--submit",
        action="store_true",
        help="Submit computed alert lists to POST /api/submit-assessment (dry-run by default).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_PAGE_LIMIT,
        help=f"Patients per page (1-20, default: {DEFAULT_PAGE_LIMIT}).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help="Maximum retry attempts per request (default: KSENSE_MAX_RETRIES or 6).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Per-request HTTP timeout in seconds (default: KSENSE_TIMEOUT_SECONDS or 15.0).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=100,
        help="Maximum pages to fetch before aborting pagination (default: 100).",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="Allow --submit even when assessed patient count is below the API-reported total.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print structured JSON output instead of a human-readable summary.",
    )
    parser.add_argument(
        "--details",
        action="store_true",
        help="Include per-patient score breakdowns in text or JSON output.",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to optional .env file (default: .env).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Emit INFO progress logs to stderr (warnings always log to stderr).",
    )
    return parser


def format_summary_text(summary: RiskSummary, *, include_details: bool = False) -> str:
    """Format a RiskSummary as human-readable text with optional per-patient details."""
    alerts = summary.alerts
    high_risk_text = ", ".join(alerts.high_risk_patients)
    fever_text = ", ".join(alerts.fever_patients)
    dq_text = ", ".join(alerts.data_quality_issues)

    lines = [
        (
            f"Processed {len(summary.assessments)} patients "
            f"(skipped: {summary.skipped_records}, duplicates: {summary.duplicate_records})"
        ),
        f"High-Risk Patients ({len(alerts.high_risk_patients)}): {high_risk_text}",
        f"Fever Patients ({len(alerts.fever_patients)}): {fever_text}",
        f"Data Quality Issues ({len(alerts.data_quality_issues)}): {dq_text}",
    ]

    if include_details:
        lines.append("")
        lines.append("Per-patient breakdown:")
        for item in summary.assessments:
            flags: list[str] = []
            if item.is_high_risk:
                flags.append("HIGH_RISK")
            if item.has_fever:
                flags.append("FEVER")
            if item.has_data_quality_issue:
                flags.append("DATA_QUALITY")
            flag_text = f" [{', '.join(flags)}]" if flags else ""
            issue_text = f" | issues: {'; '.join(item.issues)}" if item.issues else ""
            lines.append(
                f"  {item.patient_id}: total={item.total_score} "
                f"(bp={item.blood_pressure.score}/{item.blood_pressure.category}, "
                f"temp={item.temperature.score}/{item.temperature.category}, "
                f"age={item.age.score}/{item.age.category}){flag_text}{issue_text}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ksense-assessment CLI and return an exit status code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    pkg_logger = logging.getLogger("ksense_assessment")
    prev_level = pkg_logger.level
    handler: logging.StreamHandler[TextIO] = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    pkg_logger.setLevel(logging.INFO if args.verbose else logging.WARNING)
    pkg_logger.addHandler(handler)

    try:
        return _run_cli(args)
    finally:
        pkg_logger.removeHandler(handler)
        pkg_logger.setLevel(prev_level)


def _run_cli(args: argparse.Namespace) -> int:
    """Execute the parsed CLI workflow and return an exit status code."""
    try:
        settings = load_settings(
            env_path=args.env_file,
            page_limit=args.limit,
            max_retries=args.max_retries,
            timeout_seconds=args.timeout,
        )
        if args.max_pages < 1:
            raise ValueError(f"max_pages must be >= 1, got {args.max_pages}")
        client = DemoMedClient(
            api_key=settings.api_key,
            base_url=settings.base_url,
            max_retries=settings.max_retries,
            timeout_seconds=settings.timeout_seconds,
        )
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    try:
        try:
            raw_patients = client.fetch_all_patients(
                limit=settings.page_limit,
                max_pages=args.max_pages,
                deduplicate=False,
            )
            summary = assess_patients(raw_patients)
            if args.submit and not summary.assessments:
                print(
                    "Refusing to submit: 0 valid patient assessments computed.",
                    file=sys.stderr,
                )
                return 1
            expected_total = client.last_expected_total
            total_accounted = (
                len(summary.assessments) + summary.skipped_records + summary.duplicate_records
            )
            if (
                args.submit
                and expected_total is not None
                and total_accounted < expected_total
                and not args.allow_partial
            ):
                print(
                    f"Refusing to submit incomplete dataset: processed {total_accounted} "
                    f"records ({len(summary.assessments)} assessed, {summary.skipped_records} "
                    f"skipped, {summary.duplicate_records} duplicates), but API reported "
                    f"total={expected_total}. Pass --allow-partial to override.",
                    file=sys.stderr,
                )
                return 1
            submission = client.submit_assessment(summary.alerts) if args.submit else None
        except ApiError as exc:
            print(f"API error: {exc}", file=sys.stderr)
            return 1

        if args.json_output:
            output: dict[str, object] = {
                "total_patients": len(summary.assessments),
                "skipped_records": summary.skipped_records,
                "duplicate_records": summary.duplicate_records,
                "payload": summary.alerts.to_payload(),
            }
            if args.details:
                output["details"] = [
                    {
                        "patient_id": item.patient_id,
                        "total_score": item.total_score,
                        "blood_pressure": {
                            "score": item.blood_pressure.score,
                            "category": item.blood_pressure.category,
                            "is_valid": item.blood_pressure.is_valid,
                        },
                        "temperature": {
                            "score": item.temperature.score,
                            "category": item.temperature.category,
                            "is_valid": item.temperature.is_valid,
                        },
                        "age": {
                            "score": item.age.score,
                            "category": item.age.category,
                            "is_valid": item.age.is_valid,
                        },
                        "is_high_risk": item.is_high_risk,
                        "has_fever": item.has_fever,
                        "has_data_quality_issue": item.has_data_quality_issue,
                        "issues": list(item.issues),
                    }
                    for item in summary.assessments
                ]
            if submission is not None:
                output["submission"] = submission.raw_response
            print(json.dumps(output, indent=2))
        else:
            print(format_summary_text(summary, include_details=args.details))
            if submission is not None:
                print("")
                print("Submission response:")
                print(json.dumps(submission.raw_response, indent=2))
            else:
                print("")
                print(
                    "Dry run complete. Re-run with --submit to POST results to the assessment API."
                )
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0

    return 0
