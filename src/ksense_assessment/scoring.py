"""Pure, deterministic patient vital parsing and risk scoring rules."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation

from .models import (
    AGE_MID_MAX,
    AGE_MID_MIN,
    BP_ELEVATED_SYSTOLIC,
    BP_STAGE1_DIASTOLIC,
    BP_STAGE1_SYSTOLIC,
    BP_STAGE2_DIASTOLIC,
    BP_STAGE2_SYSTOLIC,
    TEMP_HIGH_FEVER_MIN,
    TEMP_LOW_FEVER_MIN,
    AlertLists,
    FieldScore,
    PatientAssessment,
    RiskSummary,
)

logger = logging.getLogger(__name__)

_SIGNED_ASCII_NUMBER_RE = re.compile(r"\A-?[0-9]+(?:\.[0-9]+)?\Z")
_UNSIGNED_ASCII_NUMBER_RE = re.compile(r"\A[0-9]+(?:\.[0-9]+)?\Z")
_INLINE_WHITESPACE = " \t"

_BP_STAGE_LABELS = {
    0: "normal",
    1: "elevated",
    2: "stage_1",
    3: "stage_2",
}


def _parse_strict_decimal(value: object) -> Decimal | None:
    """Parse an int, finite float, Decimal, or strict ASCII decimal string.

    Accepts JSON numeric types (``int``, finite ``float`` including numeric literals
    like ``1e2`` converted via ``Decimal(str(value))`` to avoid IEEE-754 binary
    boundary drift) and finite ``Decimal`` values. String inputs must match
    ``\\A-?[0-9]+(?:\\.[0-9]+)?\\Z`` after stripping outer spaces/tabs, rejecting
    line breaks (``\\r``/``\\n``), leading ``+``, non-ASCII Unicode digits, numeric
    underscores, and scientific notation strings (e.g. ``"1e2"``). Also rejects
    ``bool`` and ``NaN``/``Infinity``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, str):
        stripped = value.strip(_INLINE_WHITESPACE)
        if not stripped or not _SIGNED_ASCII_NUMBER_RE.match(stripped):
            return None
        try:
            parsed = Decimal(stripped)
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None


def _format_vital_summary(field: FieldScore) -> str:
    """Format a compact field summary for duplicate-conflict diagnostic logs."""
    if isinstance(field.parsed_value, tuple):
        val = f"{field.parsed_value[0]}/{field.parsed_value[1]}"
        return f"{field.score}/{field.category}({val})"
    if field.parsed_value is not None:
        return f"{field.score}/{field.category}({field.parsed_value})"
    return f"{field.score}/{field.category}"


def score_blood_pressure(value: object, *, field_present: bool = True) -> FieldScore:
    """Score a blood pressure reading formatted as '<systolic>/<diastolic>'.

    Rules:
    - Normal (Systolic < 120 AND Diastolic < 80): 0 points
    - Elevated (Systolic 120-129 AND Diastolic < 80): 1 point
    - Stage 1 (Systolic 130-139 OR Diastolic 80-89): 2 points
    - Stage 2 (Systolic >= 140 OR Diastolic >= 90): 3 points
    - If systolic and diastolic fall in different stages, use the higher risk stage.
    - Missing, null, empty, or malformed values score 0 and flag a data quality issue.

    Policy notes:
    - Accepts unsigned ASCII integer or decimal components (e.g. ``"129.5/79.5"``)
      with optional spaces/tabs around ``/``; rejects line breaks (``\\r``/``\\n``),
      leading signs (``+``/``-``), non-positive readings (``<= 0``), non-ASCII
      digits, underscores, and scientific-notation strings.
    - Does not impose clinical lower bounds (e.g. sepsis hypotension ``"88/55"``
      is valid ``normal``) and does not reject inverted/equal pairs (e.g.
      ``"80/120"``, ``"90/90"``) so independent-component mixed-stage rules remain
      strictly spec-compliant.
    """
    if not field_present:
        return FieldScore(0, False, "invalid", "blood_pressure: missing field")
    if value is None:
        return FieldScore(0, False, "invalid", "blood_pressure: null")
    if not isinstance(value, str):
        return FieldScore(
            0,
            False,
            "invalid",
            f"blood_pressure: expected string, got {type(value).__name__}",
        )

    stripped = value.strip(_INLINE_WHITESPACE)
    if not stripped:
        return FieldScore(0, False, "invalid", "blood_pressure: empty")

    parts = stripped.split("/")
    if len(parts) != 2:
        return FieldScore(
            0,
            False,
            "invalid",
            f"blood_pressure: malformed format ({value!r})",
        )

    sys_raw = parts[0].strip(_INLINE_WHITESPACE)
    dia_raw = parts[1].strip(_INLINE_WHITESPACE)
    if not _UNSIGNED_ASCII_NUMBER_RE.match(sys_raw) or not _UNSIGNED_ASCII_NUMBER_RE.match(
        dia_raw
    ):
        return FieldScore(
            0,
            False,
            "invalid",
            f"blood_pressure: missing or non-numeric reading ({value!r})",
        )

    systolic = Decimal(sys_raw)
    diastolic = Decimal(dia_raw)

    if systolic <= 0 or diastolic <= 0:
        return FieldScore(
            0,
            False,
            "invalid",
            f"blood_pressure: non-positive reading ({value!r})",
        )

    if systolic >= BP_STAGE2_SYSTOLIC:
        sys_stage = 3
    elif systolic >= BP_STAGE1_SYSTOLIC:
        sys_stage = 2
    elif systolic >= BP_ELEVATED_SYSTOLIC:
        sys_stage = 1
    else:
        sys_stage = 0

    if diastolic >= BP_STAGE2_DIASTOLIC:
        dia_stage = 3
    elif diastolic >= BP_STAGE1_DIASTOLIC:
        dia_stage = 2
    else:
        dia_stage = 0

    stage_score = max(sys_stage, dia_stage)
    return FieldScore(
        score=stage_score,
        is_valid=True,
        category=_BP_STAGE_LABELS[stage_score],
        issue=None,
        parsed_value=(systolic, diastolic),
    )


def score_temperature(value: object, *, field_present: bool = True) -> FieldScore:
    """Score a body temperature reading in Fahrenheit.

    Rules:
    - Normal (<= 99.5 F): 0 points
    - Low Fever (99.6 - 100.9 F): 1 point
    - High Fever (>= 101.0 F): 2 points
    - Missing, null, empty, non-positive, or non-numeric values score 0 and flag a
      data quality issue.

    Policy notes:
    - Continuous-boundary interpretation: values in ``(99.5, 99.6)`` (e.g. ``99.55``)
      score 0 (``normal``, no fever) and values in ``(100.9, 101.0)`` (e.g. ``100.95``)
      score 1 (``low_fever``), aligning directly with ``>= 99.6`` and ``>= 101.0``.
    - Rejects ``<= 0 F`` (including ``0``, ``-0``, and negative values) while keeping
      positive hypothermia readings (e.g. ``96.2 F``, ``96.8 F``) valid ``normal``.
    - Rejects line breaks (``\\r``/``\\n``), leading ``+``, non-ASCII digits,
      underscores, and scientific-notation strings (while finite float JSON numbers
      such as ``1e2`` parse as ``100.0``).
    """
    if not field_present:
        return FieldScore(0, False, "invalid", "temperature: missing field")
    if value is None:
        return FieldScore(0, False, "invalid", "temperature: null")
    if isinstance(value, str) and not value.strip(_INLINE_WHITESPACE):
        return FieldScore(0, False, "invalid", "temperature: empty")

    temp = _parse_strict_decimal(value)
    if temp is None:
        return FieldScore(
            0,
            False,
            "invalid",
            f"temperature: invalid numeric value ({value!r})",
        )

    if temp <= 0:
        return FieldScore(
            0,
            False,
            "invalid",
            f"temperature: non-positive value ({value!r})",
        )

    if temp >= TEMP_HIGH_FEVER_MIN:
        return FieldScore(2, True, "high_fever", None, temp)
    if temp >= TEMP_LOW_FEVER_MIN:
        return FieldScore(1, True, "low_fever", None, temp)
    return FieldScore(0, True, "normal", None, temp)


def score_age(value: object, *, field_present: bool = True) -> FieldScore:
    """Score patient age in years.

    Rules:
    - Under 40 (< 40): 0 points
    - 40 to 65 (40 - 65 inclusive): 1 point
    - Over 65 (> 65): 2 points
    - Missing, null, empty, negative, or non-numeric values score 0 and flag a data
      quality issue.

    Policy notes:
    - Age ``0`` is valid (``under_40``); negative values and signed zero (``-0``,
      ``-0.0``, ``"-0"``) are rejected.
    - Decimal ages (e.g. ``65.5`` -> ``over_65``) are accepted; line breaks
      (``\\r``/``\\n``), leading ``+``, non-ASCII digits, underscores, and
      scientific-notation strings are rejected.
    """
    if not field_present:
        return FieldScore(0, False, "invalid", "age: missing field")
    if value is None:
        return FieldScore(0, False, "invalid", "age: null")
    if isinstance(value, str) and not value.strip(_INLINE_WHITESPACE):
        return FieldScore(0, False, "invalid", "age: empty")

    age = _parse_strict_decimal(value)
    if age is None:
        return FieldScore(
            0,
            False,
            "invalid",
            f"age: invalid numeric value ({value!r})",
        )

    if age < 0 or age.is_signed():
        return FieldScore(
            0,
            False,
            "invalid",
            f"age: negative value ({value!r})",
        )

    if age < AGE_MID_MIN:
        return FieldScore(0, True, "under_40", None, age)
    if age <= AGE_MID_MAX:
        return FieldScore(1, True, "40_to_65", None, age)
    return FieldScore(2, True, "over_65", None, age)


def assess_patient(record: object) -> PatientAssessment | None:
    """Evaluate a single raw patient dictionary, returning None if patient_id is missing."""
    if not isinstance(record, Mapping):
        logger.warning("Skipping non-mapping patient record: %r", record)
        return None

    raw_id = record.get("patient_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        logger.warning("Skipping patient record with missing/invalid patient_id: %r", record)
        return None

    patient_id = raw_id.strip()
    bp_score = score_blood_pressure(
        record.get("blood_pressure"),
        field_present="blood_pressure" in record,
    )
    temp_score = score_temperature(
        record.get("temperature"),
        field_present="temperature" in record,
    )
    age_score = score_age(
        record.get("age"),
        field_present="age" in record,
    )
    return PatientAssessment(
        patient_id=patient_id,
        blood_pressure=bp_score,
        temperature=temp_score,
        age=age_score,
    )


def assess_patients(records: Iterable[object]) -> RiskSummary:
    """Score an iterable of patient records and build deduplicated alert lists.

    Records missing a valid ``patient_id`` increment ``skipped_records``. Subsequent
    records with a previously seen normalized ``patient_id`` are ignored (first-seen
    wins) and increment ``duplicate_records`` so that
    ``len(assessments) + skipped_records + duplicate_records`` equals the input count.
    """
    assessments: list[PatientAssessment] = []
    seen_by_id: dict[str, PatientAssessment] = {}
    skipped = 0
    duplicates = 0

    for record in records:
        assessment = assess_patient(record)
        if assessment is None:
            skipped += 1
            continue
        existing = seen_by_id.get(assessment.patient_id)
        if existing is not None:
            duplicates += 1
            if existing != assessment:
                logger.warning(
                    "Conflicting duplicate patient_id %s ignored "
                    "(kept total=%d bp=%s temp=%s age=%s; "
                    "dropped total=%d bp=%s temp=%s age=%s)",
                    assessment.patient_id,
                    existing.total_score,
                    _format_vital_summary(existing.blood_pressure),
                    _format_vital_summary(existing.temperature),
                    _format_vital_summary(existing.age),
                    assessment.total_score,
                    _format_vital_summary(assessment.blood_pressure),
                    _format_vital_summary(assessment.temperature),
                    _format_vital_summary(assessment.age),
                )
            else:
                logger.warning("Duplicate patient_id %s ignored", assessment.patient_id)
            continue
        seen_by_id[assessment.patient_id] = assessment
        assessments.append(assessment)

    high_risk = [a.patient_id for a in assessments if a.is_high_risk]
    fever = [a.patient_id for a in assessments if a.has_fever]
    data_quality = [a.patient_id for a in assessments if a.has_data_quality_issue]

    return RiskSummary(
        assessments=assessments,
        alerts=AlertLists(
            high_risk_patients=high_risk,
            fever_patients=fever,
            data_quality_issues=data_quality,
        ),
        skipped_records=skipped,
        duplicate_records=duplicates,
    )
