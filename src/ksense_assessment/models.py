"""Domain data models and centralized thresholds for patient risk scoring."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

BP_ELEVATED_SYSTOLIC = Decimal("120")
BP_STAGE1_SYSTOLIC = Decimal("130")
BP_STAGE2_SYSTOLIC = Decimal("140")
BP_STAGE1_DIASTOLIC = Decimal("80")
BP_STAGE2_DIASTOLIC = Decimal("90")

TEMP_LOW_FEVER_MIN = Decimal("99.6")
TEMP_HIGH_FEVER_MIN = Decimal("101.0")
FEVER_TEMP_THRESHOLD = TEMP_LOW_FEVER_MIN

AGE_MID_MIN = Decimal("40")
AGE_MID_MAX = Decimal("65")

HIGH_RISK_THRESHOLD = 4


def _coerce_temperature_decimal(value: object) -> Decimal | None:
    """Convert a parsed temperature value to a finite Decimal when possible."""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value)) if math.isfinite(value) else None
    return None


@dataclass(frozen=True)
class FieldScore:
    """Result of validating and scoring a single patient vital or demographic field."""

    score: int
    is_valid: bool
    category: str
    issue: str | None = None
    parsed_value: Decimal | tuple[Decimal, Decimal] | None = None


@dataclass(frozen=True)
class PatientAssessment:
    """Complete risk breakdown for a single patient record."""

    patient_id: str
    blood_pressure: FieldScore
    temperature: FieldScore
    age: FieldScore

    @property
    def total_score(self) -> int:
        """Sum of blood pressure, temperature, and age risk scores."""
        return self.blood_pressure.score + self.temperature.score + self.age.score

    @property
    def is_high_risk(self) -> bool:
        """Return True when total risk score meets or exceeds HIGH_RISK_THRESHOLD."""
        return self.total_score >= HIGH_RISK_THRESHOLD

    @property
    def has_fever(self) -> bool:
        """Return True when the patient has a valid temperature >= TEMP_LOW_FEVER_MIN."""
        if not self.temperature.is_valid:
            return False
        if self.temperature.parsed_value is None:
            return self.temperature.score >= 1
        temp = _coerce_temperature_decimal(self.temperature.parsed_value)
        return temp is not None and temp >= TEMP_LOW_FEVER_MIN

    @property
    def issues(self) -> tuple[str, ...]:
        """Return all non-null data quality issue descriptions across scored fields."""
        return tuple(
            field.issue
            for field in (self.blood_pressure, self.temperature, self.age)
            if field.issue is not None
        )

    @property
    def has_data_quality_issue(self) -> bool:
        """Return True if any vital or demographic field failed validation."""
        return not (
            self.blood_pressure.is_valid
            and self.temperature.is_valid
            and self.age.is_valid
        )


@dataclass(frozen=True)
class AlertLists:
    """Alert lists formatted for the POST /api/submit-assessment payload."""

    high_risk_patients: list[str]
    fever_patients: list[str]
    data_quality_issues: list[str]

    def to_payload(self) -> dict[str, list[str]]:
        """Return a defensive copy of alert lists formatted for JSON submission."""
        return {
            "high_risk_patients": list(self.high_risk_patients),
            "fever_patients": list(self.fever_patients),
            "data_quality_issues": list(self.data_quality_issues),
        }


@dataclass(frozen=True)
class RiskSummary:
    """Aggregated patient assessments, derived alert lists, and record accounting."""

    assessments: list[PatientAssessment]
    alerts: AlertLists
    skipped_records: int = 0
    duplicate_records: int = 0


@dataclass(frozen=True)
class SubmissionResult:
    """Response returned by POST /api/submit-assessment."""

    status_code: int
    raw_response: dict[str, Any]
