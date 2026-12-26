"""Unit tests for patient risk scoring rules, models, and alert categorization."""

from __future__ import annotations

import logging
import math
from decimal import Decimal

import pytest

from ksense_assessment.models import (
    AGE_MID_MAX,
    AGE_MID_MIN,
    BP_ELEVATED_SYSTOLIC,
    BP_STAGE1_DIASTOLIC,
    BP_STAGE1_SYSTOLIC,
    BP_STAGE2_DIASTOLIC,
    BP_STAGE2_SYSTOLIC,
    FEVER_TEMP_THRESHOLD,
    HIGH_RISK_THRESHOLD,
    TEMP_HIGH_FEVER_MIN,
    TEMP_LOW_FEVER_MIN,
    AlertLists,
    FieldScore,
    PatientAssessment,
    RiskSummary,
)
from ksense_assessment.scoring import (
    assess_patient,
    assess_patients,
    score_age,
    score_blood_pressure,
    score_temperature,
)


class TestBloodPressureScoring:
    @pytest.mark.parametrize(
        ("reading", "expected_score", "expected_category"),
        [
            # Normal: Systolic < 120 AND Diastolic < 80 (including valid hypotension)
            ("88/55", 0, "normal"),
            ("110/70", 0, "normal"),
            ("119/79", 0, "normal"),
            # Elevated: Systolic 120-129 AND Diastolic < 80
            ("120/79", 1, "elevated"),
            ("125/70", 1, "elevated"),
            ("129/79", 1, "elevated"),
            # Stage 1: Systolic 130-139 OR Diastolic 80-89
            ("130/79", 2, "stage_1"),
            ("139/79", 2, "stage_1"),
            ("119/80", 2, "stage_1"),
            ("119/89", 2, "stage_1"),
            ("130/80", 2, "stage_1"),
            ("139/89", 2, "stage_1"),
            # Stage 2: Systolic >= 140 OR Diastolic >= 90
            ("140/79", 3, "stage_2"),
            ("140/90", 3, "stage_2"),
            ("119/90", 3, "stage_2"),
            ("200/110", 3, "stage_2"),
            # Whitespace around components (spaces/tabs allowed)
            (" 120 / 78 ", 1, "elevated"),
            ("\t120\t/\t78\t", 1, "elevated"),
            # Decimal BP components
            ("119.9/79.9", 0, "normal"),
            ("129.5/79.5", 1, "elevated"),
            ("130.0/79.5", 2, "stage_1"),
            ("119.5/80.0", 2, "stage_1"),
            ("140.0/79.5", 3, "stage_2"),
            ("119.5/90.0", 3, "stage_2"),
            # Inverted/equal BP kept valid per independent-component spec
            ("80/120", 3, "stage_2"),
            ("90/90", 3, "stage_2"),
            ("70/85", 2, "stage_1"),
        ],
    )
    def test_valid_boundaries(
        self, reading: str, expected_score: int, expected_category: str
    ) -> None:
        result = score_blood_pressure(reading)
        assert result.is_valid is True
        assert result.score == expected_score
        assert result.category == expected_category
        assert result.issue is None
        assert isinstance(result.parsed_value, tuple)
        assert len(result.parsed_value) == 2
        assert isinstance(result.parsed_value[0], Decimal)
        assert isinstance(result.parsed_value[1], Decimal)

    @pytest.mark.parametrize(
        ("reading", "expected_score", "expected_category"),
        [
            # Systolic Normal (0) vs Diastolic Stage 1 (2) -> Stage 1 (2)
            ("115/85", 2, "stage_1"),
            # Systolic Normal (0) vs Diastolic Stage 2 (3) -> Stage 2 (3)
            ("115/95", 3, "stage_2"),
            # Systolic Elevated (1) vs Diastolic Stage 1 (2) -> Stage 1 (2)
            ("120/80", 2, "stage_1"),
            ("125/80", 2, "stage_1"),
            ("125/82", 2, "stage_1"),
            # Systolic Elevated (1) vs Diastolic Stage 2 (3) -> Stage 2 (3)
            ("129/90", 3, "stage_2"),
            # Systolic Stage 1 (2) vs Diastolic Normal (0) -> Stage 1 (2)
            ("135/72", 2, "stage_1"),
            # Systolic Stage 1 (2) vs Diastolic Stage 2 (3) -> Stage 2 (3)
            ("135/95", 3, "stage_2"),
            # Systolic Stage 2 (3) vs Diastolic Normal (0) -> Stage 2 (3)
            ("145/75", 3, "stage_2"),
            # Systolic Stage 2 (3) vs Diastolic Stage 1 (2) -> Stage 2 (3)
            ("165/88", 3, "stage_2"),
        ],
    )
    def test_mixed_systolic_and_diastolic_stages_use_higher_risk(
        self, reading: str, expected_score: int, expected_category: str
    ) -> None:
        result = score_blood_pressure(reading)
        assert result.is_valid is True
        assert result.score == expected_score
        assert result.category == expected_category

    @pytest.mark.parametrize(
        "bad_value",
        [
            None,
            "",
            "   ",
            "150/",
            "/90",
            "/",
            "INVALID",
            "INVALID_BP_FORMAT",
            "N/A",
            "120",
            "120/80/60",
            "-120/80",
            "120/-80",
            "+120/80",
            "120/+80",
            "-0/80",
            "120/-0",
            "0/80",
            "120/0",
            "0.0/80",
            "120/0.0",
            "120/abc",
            "abc/80",
            "१२०/८०",
            "١٢٠/٨٠",
            "1_20/80",
            "120/8_0",
            "1e2/80",
            "120/8e1",
            "120./80",
            ".120/80",
            "120/80\n",
            "120\n/80",
            "120/80\r\n",
            "\n120/80",
            "120/\r80",
            "\n",
            120,
            True,
            {"systolic": 120, "diastolic": 80},
        ],
    )
    def test_invalid_values_score_zero_and_flag_issue(self, bad_value: object) -> None:
        result = score_blood_pressure(bad_value)
        assert result.is_valid is False
        assert result.score == 0
        assert result.category == "invalid"
        assert result.issue is not None
        assert result.parsed_value is None

    def test_missing_field_scores_zero_and_flags_issue(self) -> None:
        result = score_blood_pressure(None, field_present=False)
        assert result.is_valid is False
        assert result.score == 0
        assert result.issue == "blood_pressure: missing field"


class TestTemperatureScoring:
    @pytest.mark.parametrize(
        ("temp", "expected_score", "expected_category"),
        [
            # Normal (<= 99.5, preserving positive hypothermia & continuous (99.5, 99.6))
            (96.2, 0, "normal"),
            (96.8, 0, "normal"),
            (98.6, 0, "normal"),
            (" 98.6 ", 0, "normal"),
            (Decimal("98.6"), 0, "normal"),
            (99, 0, "normal"),
            (99.5, 0, "normal"),
            ("99.5", 0, "normal"),
            (Decimal("99.5"), 0, "normal"),
            (99.55, 0, "normal"),
            ("99.55", 0, "normal"),
            # Low Fever (99.6 - 100.9, continuous (100.9, 101.0))
            (99.6, 1, "low_fever"),
            ("99.6", 1, "low_fever"),
            ("  99.6  ", 1, "low_fever"),
            (Decimal("99.6"), 1, "low_fever"),
            (1e2, 1, "low_fever"),
            (100.1, 1, "low_fever"),
            (100.9, 1, "low_fever"),
            ("100.9", 1, "low_fever"),
            (100.95, 1, "low_fever"),
            ("100.95", 1, "low_fever"),
            # High Fever (>= 101.0)
            (101.0, 2, "high_fever"),
            (101, 2, "high_fever"),
            ("101.0", 2, "high_fever"),
            ("\t101.0\t", 2, "high_fever"),
            (Decimal("101.0"), 2, "high_fever"),
            (104.1, 2, "high_fever"),
        ],
    )
    def test_valid_boundaries(
        self, temp: object, expected_score: int, expected_category: str
    ) -> None:
        result = score_temperature(temp)
        assert result.is_valid is True
        assert result.score == expected_score
        assert result.category == expected_category
        assert result.issue is None
        assert isinstance(result.parsed_value, Decimal)

    @pytest.mark.parametrize(
        "bad_value",
        [
            None,
            "",
            "   ",
            "TEMP_ERROR",
            "invalid",
            "N/A",
            "98.6F",
            "NaN",
            "Infinity",
            0,
            0.0,
            -0.0,
            "0",
            "0.0",
            "-0",
            "-0.0",
            -1,
            -10,
            -98.6,
            "-98.6",
            Decimal("0"),
            Decimal("-0"),
            Decimal("-10"),
            "+99.6",
            "+98.6",
            "+0",
            "٩٨.٦",
            "१००.५",
            "9_8.6",
            "10_1.0",
            "1e2",
            "9.86e1",
            "98.6\n",
            "98.6\r\n",
            "\n98.6",
            "98.6\r",
            "\n",
            Decimal("NaN"),
            Decimal("sNaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            math.nan,
            math.inf,
            -math.inf,
            True,
            False,
            [],
        ],
    )
    def test_invalid_values_score_zero_and_flag_issue(self, bad_value: object) -> None:
        result = score_temperature(bad_value)
        assert result.is_valid is False
        assert result.score == 0
        assert result.category == "invalid"
        assert result.issue is not None
        assert result.parsed_value is None

    def test_missing_field_scores_zero_and_flags_issue(self) -> None:
        result = score_temperature(None, field_present=False)
        assert result.is_valid is False
        assert result.score == 0
        assert result.issue == "temperature: missing field"


class TestAgeScoring:
    @pytest.mark.parametrize(
        ("age", "expected_score", "expected_category"),
        [
            # Under 40 (< 40)
            (0, 0, "under_40"),
            (0.0, 0, "under_40"),
            ("0", 0, "under_40"),
            ("0.0", 0, "under_40"),
            (Decimal("0"), 0, "under_40"),
            (17, 0, "under_40"),
            (39, 0, "under_40"),
            (39.5, 0, "under_40"),
            ("39", 0, "under_40"),
            (" 39 ", 0, "under_40"),
            (Decimal("39"), 0, "under_40"),
            # 40-65 inclusive
            (40, 1, "40_to_65"),
            (40.0, 1, "40_to_65"),
            ("40", 1, "40_to_65"),
            (" 40 ", 1, "40_to_65"),
            (Decimal("40"), 1, "40_to_65"),
            (52, 1, "40_to_65"),
            (65, 1, "40_to_65"),
            (65.0, 1, "40_to_65"),
            ("65", 1, "40_to_65"),
            (Decimal("65"), 1, "40_to_65"),
            # Over 65 (> 65)
            (65.5, 2, "over_65"),
            ("65.5", 2, "over_65"),
            (66, 2, "over_65"),
            ("66", 2, "over_65"),
            ("  66  ", 2, "over_65"),
            (Decimal("66"), 2, "over_65"),
            (1e2, 2, "over_65"),
            (95, 2, "over_65"),
        ],
    )
    def test_valid_boundaries(
        self, age: object, expected_score: int, expected_category: str
    ) -> None:
        result = score_age(age)
        assert result.is_valid is True
        assert result.score == expected_score
        assert result.category == expected_category
        assert result.issue is None
        assert isinstance(result.parsed_value, Decimal)

    @pytest.mark.parametrize(
        "bad_value",
        [
            None,
            "",
            "   ",
            "fifty-three",
            "unknown",
            "45 years",
            -1,
            "-5",
            -0.0,
            "-0",
            "-0.0",
            Decimal("-0"),
            Decimal("-0.0"),
            Decimal("-1"),
            "+45",
            "+0",
            "٤٥",
            "६६",
            "4_5",
            "6_6",
            "1e2",
            "4.5e1",
            "45\n",
            "45\r\n",
            "\n45",
            "45\r",
            "\n",
            Decimal("NaN"),
            Decimal("sNaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            math.nan,
            math.inf,
            -math.inf,
            True,
            False,
            {},
        ],
    )
    def test_invalid_values_score_zero_and_flag_issue(self, bad_value: object) -> None:
        result = score_age(bad_value)
        assert result.is_valid is False
        assert result.score == 0
        assert result.category == "invalid"
        assert result.issue is not None
        assert result.parsed_value is None

    def test_missing_field_scores_zero_and_flags_issue(self) -> None:
        result = score_age(None, field_present=False)
        assert result.is_valid is False
        assert result.score == 0
        assert result.issue == "age: missing field"


class TestAlertCategorization:
    def test_combined_alert_rules_and_overlaps(self) -> None:
        records = [
            # Total 3: BP 120/80 (Stage 1 = 2) + Temp 98.6 (0) + Age 45 (1) -> NOT high risk
            {
                "patient_id": "P001",
                "blood_pressure": "120/80",
                "temperature": 98.6,
                "age": 45,
                "medications": "n/a",
            },
            # Total 4 with invalid temp: BP 150/95 (3) + Temp TEMP_ERROR (0) + Age 41 (1)
            # -> BOTH high_risk AND data_quality_issues
            {
                "patient_id": "P002",
                "blood_pressure": "150/95",
                "temperature": "TEMP_ERROR",
                "age": 41,
            },
            # Total 4 via mixed-stage BP: BP 125/80 (Stage 1 = 2) + Temp 101.5 (2) + Age 35 (0)
            # -> BOTH high_risk AND fever
            {
                "patient_id": "P003",
                "blood_pressure": "125/80",
                "temperature": 101.5,
                "age": 35,
            },
            # Invalid BP + exact fever threshold 99.6 -> BOTH fever AND data_quality_issues
            {
                "patient_id": "P004",
                "blood_pressure": "150/",
                "temperature": 99.6,
                "age": 54,
            },
            # Missing BP key entirely -> data_quality_issues
            {
                "patient_id": "P005",
                "temperature": 99.5,
                "age": 47,
            },
            # Null age + Stage 2 BP (3) -> total 3, data_quality_issues only
            {
                "patient_id": "P006",
                "blood_pressure": "145/90",
                "temperature": 98.6,
                "age": None,
            },
            # Non-numeric age -> data_quality_issues only
            {
                "patient_id": "P007",
                "blood_pressure": "156/94",
                "temperature": 99.0,
                "age": "fifty-three",
            },
            # Boundary age 39 (0) + Elevated BP (1) + High Fever (2) = 3 -> fever only
            {
                "patient_id": "P008",
                "blood_pressure": "120/78",
                "temperature": 104.1,
                "age": 39,
            },
        ]

        summary = assess_patients(records)
        assert summary.skipped_records == 0
        assert summary.duplicate_records == 0
        assert summary.alerts.high_risk_patients == ["P002", "P003"]
        assert summary.alerts.fever_patients == ["P003", "P004", "P008"]
        assert summary.alerts.data_quality_issues == ["P002", "P004", "P005", "P006", "P007"]

    def test_triple_overlap_patient_appears_in_all_three_alert_lists(self) -> None:
        records = [
            # BP Stage 2 (3) + High Fever 101.5 (2) + invalid age (0) = total 5
            {
                "patient_id": "P_TRIPLE",
                "blood_pressure": "150/95",
                "temperature": 101.5,
                "age": "unknown",
            },
        ]

        summary = assess_patients(records)
        assert summary.alerts.high_risk_patients == ["P_TRIPLE"]
        assert summary.alerts.fever_patients == ["P_TRIPLE"]
        assert summary.alerts.data_quality_issues == ["P_TRIPLE"]
        assert summary.assessments[0].total_score == 5
        assert summary.assessments[0].is_high_risk is True
        assert summary.assessments[0].has_fever is True
        assert summary.assessments[0].has_data_quality_issue is True

    def test_multi_issue_patient_listed_once_with_all_issue_messages(self) -> None:
        records = [
            {
                "patient_id": "P_MULTI",
                "temperature": "TEMP_ERROR",
                "age": None,
            },
        ]

        summary = assess_patients(records)
        assert summary.alerts.data_quality_issues == ["P_MULTI"]
        assessment = summary.assessments[0]
        assert assessment.total_score == 0
        assert len(assessment.issues) == 3
        assert assessment.issues[0] == "blood_pressure: missing field"
        assert assessment.issues[1].startswith("temperature:")
        assert assessment.issues[2] == "age: null"

    @pytest.mark.parametrize(
        ("bp", "temp", "age", "expected_total", "expected_high_risk"),
        [
            # Total == 4 combinations (all high risk)
            ("110/70", 101.0, 66, 4, True),  # 0 + 2 + 2
            ("130/75", 99.6, 40, 4, True),   # 2 + 1 + 1
            ("120/75", 101.0, 65, 4, True),  # 1 + 2 + 1
            ("125/75", 100.0, 70, 4, True),  # 1 + 1 + 2
            # Total == 3 combinations (none high risk)
            ("115/75", 101.5, 50, 3, False),  # 0 + 2 + 1
            ("120/70", 99.6, 40, 3, False),   # 1 + 1 + 1
            ("130/70", 99.6, 39, 3, False),   # 2 + 1 + 0
            ("125/70", 98.6, 66, 3, False),   # 1 + 0 + 2
        ],
    )
    def test_high_risk_threshold_score_combinations(
        self,
        bp: str,
        temp: float,
        age: int,
        expected_total: int,
        expected_high_risk: bool,
    ) -> None:
        assessment = assess_patient(
            {
                "patient_id": "P_COMBO",
                "blood_pressure": bp,
                "temperature": temp,
                "age": age,
            }
        )
        assert assessment is not None
        assert assessment.total_score == expected_total
        assert assessment.is_high_risk is expected_high_risk

    def test_duplicate_and_malformed_records_are_accounted_for(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        records: list[object] = [
            {"patient_id": "P001", "blood_pressure": "140/90", "temperature": 98.6, "age": 66},
            {"patient_id": "P001", "blood_pressure": "140/90", "temperature": 98.6, "age": 66},
            {"patient_id": " P001 ", "blood_pressure": "140/90", "temperature": 98.6, "age": 66},
            {"patient_id": "", "blood_pressure": "140/90", "temperature": 98.6, "age": 66},
            {"blood_pressure": "140/90", "temperature": 98.6, "age": 66},
            "not-a-dict",
        ]

        with caplog.at_level(logging.WARNING):
            summary = assess_patients(records)

        assert len(summary.assessments) == 1
        assert summary.skipped_records == 3
        assert summary.duplicate_records == 2
        assert (
            len(summary.assessments) + summary.skipped_records + summary.duplicate_records
            == len(records)
        )
        assert summary.alerts.high_risk_patients == ["P001"]
        assert "Duplicate patient_id P001 ignored" in caplog.text
        assert "Conflicting duplicate" not in caplog.text

    def test_conflicting_duplicate_keeps_first_and_logs_stronger_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        records = [
            {"patient_id": "P001", "blood_pressure": "140/90", "temperature": 98.6, "age": 66},
            {"patient_id": " P001 ", "blood_pressure": "110/70", "temperature": 102.0, "age": 25},
        ]

        with caplog.at_level(logging.WARNING):
            summary = assess_patients(records)

        assert len(summary.assessments) == 1
        assert summary.skipped_records == 0
        assert summary.duplicate_records == 1
        assert summary.assessments[0].total_score == 5
        assert summary.alerts.high_risk_patients == ["P001"]
        assert summary.alerts.fever_patients == []
        assert "Conflicting duplicate patient_id P001 ignored" in caplog.text
        assert "kept total=5" in caplog.text
        assert "dropped total=2" in caplog.text

    def test_conflicting_duplicate_with_invalid_vital_logs_category_fallback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        records = [
            {
                "patient_id": "P002",
                "blood_pressure": "150/95",
                "temperature": "TEMP_ERROR",
                "age": 41,
            },
            {
                "patient_id": "P002",
                "blood_pressure": "INVALID",
                "temperature": 100.2,
                "age": None,
            },
        ]

        with caplog.at_level(logging.WARNING):
            summary = assess_patients(records)

        assert len(summary.assessments) == 1
        assert summary.skipped_records == 0
        assert summary.duplicate_records == 1
        assert summary.assessments[0].total_score == 4
        assert "Conflicting duplicate patient_id P002 ignored" in caplog.text
        assert (
            "kept total=4 bp=3/stage_2(150/95) temp=0/invalid age=1/40_to_65(41)"
            in caplog.text
        )
        assert (
            "dropped total=1 bp=0/invalid temp=1/low_fever(100.2) age=0/invalid"
            in caplog.text
        )

    def test_empty_and_generator_inputs(self) -> None:
        empty_summary = assess_patients([])
        assert empty_summary.assessments == []
        assert empty_summary.skipped_records == 0
        assert empty_summary.duplicate_records == 0
        assert empty_summary.alerts.to_payload() == {
            "high_risk_patients": [],
            "fever_patients": [],
            "data_quality_issues": [],
        }

        gen = (
            {
                "patient_id": f" P00{i} ",
                "blood_pressure": "140/90",
                "temperature": 100.0,
                "age": 50,
            }
            for i in (1, 2)
        )
        gen_summary = assess_patients(gen)
        assert [a.patient_id for a in gen_summary.assessments] == ["P001", "P002"]
        assert gen_summary.alerts.high_risk_patients == ["P001", "P002"]
        assert gen_summary.alerts.fever_patients == ["P001", "P002"]

    def test_assess_patient_trims_whitespace_padded_patient_id(self) -> None:
        assessment = assess_patient(
            {
                "patient_id": "  P009  ",
                "blood_pressure": "118/76",
                "temperature": 98.6,
                "age": 30,
            }
        )
        assert assessment is not None
        assert assessment.patient_id == "P009"
        assert assessment.total_score == 0
        assert assessment.issues == ()
        assert assessment.has_data_quality_issue is False

    @pytest.mark.parametrize(
        "bad_record",
        [
            {"age": 50},
            {"patient_id": None, "age": 50},
            {"patient_id": "", "age": 50},
            {"patient_id": "   ", "age": 50},
            {"patient_id": 123, "age": 50},
            {"patient_id": True, "age": 50},
            {"patient_id": ["P001"], "age": 50},
            "not-a-mapping",
            None,
            123,
        ],
    )
    def test_assess_patient_returns_none_for_invalid_record_or_id(
        self, bad_record: object
    ) -> None:
        assert assess_patient(bad_record) is None


class TestModels:
    def test_centralized_thresholds(self) -> None:
        assert BP_ELEVATED_SYSTOLIC == Decimal("120")
        assert BP_STAGE1_SYSTOLIC == Decimal("130")
        assert BP_STAGE2_SYSTOLIC == Decimal("140")
        assert BP_STAGE1_DIASTOLIC == Decimal("80")
        assert BP_STAGE2_DIASTOLIC == Decimal("90")
        assert TEMP_LOW_FEVER_MIN == Decimal("99.6")
        assert FEVER_TEMP_THRESHOLD == TEMP_LOW_FEVER_MIN
        assert TEMP_HIGH_FEVER_MIN == Decimal("101.0")
        assert AGE_MID_MIN == Decimal("40")
        assert AGE_MID_MAX == Decimal("65")
        assert HIGH_RISK_THRESHOLD == 4

    def test_has_fever_handles_decimal_float_int_and_missing_parsed_value(self) -> None:
        normal_bp = FieldScore(0, True, "normal", parsed_value=(Decimal("110"), Decimal("70")))
        normal_age = FieldScore(0, True, "under_40", parsed_value=Decimal("30"))

        def _make_assessment(temp_field: FieldScore) -> PatientAssessment:
            return PatientAssessment(
                patient_id="P1",
                blood_pressure=normal_bp,
                temperature=temp_field,
                age=normal_age,
            )

        def _temp_field(
            score: int, is_valid: bool, category: str, parsed_value: object = None
        ) -> FieldScore:
            return FieldScore(
                score,
                is_valid,
                category,
                issue=None if is_valid else "bad",
                parsed_value=parsed_value,  # type: ignore[arg-type]
            )

        # Float & int parsed_value constructed directly must not silently return False
        assert _make_assessment(_temp_field(1, True, "low_fever", 99.6)).has_fever is True
        assert _make_assessment(_temp_field(1, True, "low_fever", 100.2)).has_fever is True
        assert _make_assessment(_temp_field(1, True, "low_fever", 100)).has_fever is True
        assert _make_assessment(_temp_field(0, True, "normal", 99.5)).has_fever is False
        assert _make_assessment(_temp_field(0, True, "normal", 98)).has_fever is False

        # Valid score with parsed_value=None falls back to score >= 1
        assert _make_assessment(_temp_field(1, True, "low_fever")).has_fever is True
        assert _make_assessment(_temp_field(0, True, "normal")).has_fever is False

        # Invalid temperature or non-finite/bool/tuple parsed_value never triggers fever
        assert not _make_assessment(_temp_field(2, False, "invalid", Decimal("102.0"))).has_fever
        assert not _make_assessment(_temp_field(1, True, "low_fever", Decimal("NaN"))).has_fever
        assert not _make_assessment(_temp_field(1, True, "low_fever", Decimal("sNaN"))).has_fever
        assert not _make_assessment(_temp_field(1, True, "low_fever", math.nan)).has_fever
        assert not _make_assessment(_temp_field(1, True, "low_fever", math.inf)).has_fever
        assert not _make_assessment(_temp_field(1, True, "low_fever", True)).has_fever
        assert not _make_assessment(
            _temp_field(1, True, "low_fever", (Decimal("120"), Decimal("80")))
        ).has_fever

    def test_alert_lists_to_payload_returns_defensive_copies(self) -> None:
        alerts = AlertLists(
            high_risk_patients=["P1"],
            fever_patients=["P2"],
            data_quality_issues=["P3"],
        )
        payload = alerts.to_payload()
        payload["high_risk_patients"].append("MUTATED")
        payload["fever_patients"].clear()
        payload["data_quality_issues"].append("MUTATED")

        assert alerts.high_risk_patients == ["P1"]
        assert alerts.fever_patients == ["P2"]
        assert alerts.data_quality_issues == ["P3"]

    def test_risk_summary_defaults_and_compatibility(self) -> None:
        alerts = AlertLists([], [], [])
        default_summary = RiskSummary([], alerts)
        assert default_summary.skipped_records == 0
        assert default_summary.duplicate_records == 0

        positional = RiskSummary([], alerts, 2, 3)
        assert positional.skipped_records == 2
        assert positional.duplicate_records == 3
