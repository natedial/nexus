"""Tests for runtime decision calibration and v7 question set criteria."""

from __future__ import annotations

from pathlib import Path

from research_analysis_layer.evals.decision_question_set import (
    SUBTYPE_NOUL_CRITERIA,
    question_templates,
)
from research_analysis_layer.models.decision_models import (
    QUESTION_SET_VERSION,
    AnswerDistribution,
    DecisionResult,
    ShadowClassificationArtifact,
    UnitClassificationRecord,
)
from research_analysis_layer.services.decision_calibration import (
    DecisionCalibrationArtifact,
    DecisionCalibrator,
    QuestionCalibrationCurve,
    fit_calibration_artifact,
)


def _sample_shadow(
    *,
    provider: str = "jev",
    model_version: str = "jev-1.13.0",
    question_set_version: str = QUESTION_SET_VERSION,
) -> ShadowClassificationArtifact:
    return ShadowClassificationArtifact(
        document_key="doc:1",
        document_hash="hash-1",
        provider=provider,
        model_version=model_version,
        question_set_version=question_set_version,
        adapter_version="jev-adapter-v1",
        units=[
            UnitClassificationRecord(
                unit_id="chunk-1:assertion-1",
                batch_id="batch-1",
                document_key="doc:1",
                document_hash="hash-1",
                source_text="Core CPI could surprise higher if tariffs pass through.",
                provider=provider,
                model_version=model_version,
                question_set_version=question_set_version,
                adapter_version="jev-adapter-v1",
                coverage_status="full",
                results=[
                    DecisionResult(
                        question_id="is_risk_or_scenario",
                        target_unit_id="chunk-1:assertion-1",
                        status="complete",
                        distribution=AnswerDistribution(
                            probabilities={"yes": 0.9, "no": 0.08, "uncertain": 0.02},
                            selected="yes",
                            raw_probability=0.9,
                        ),
                    ),
                    DecisionResult(
                        question_id="statement_type",
                        target_unit_id="chunk-1:assertion-1",
                        status="complete",
                        distribution=AnswerDistribution(
                            probabilities={"assertion": 0.85, "evidence_report": 0.15},
                            selected="assertion",
                            raw_probability=0.85,
                        ),
                    ),
                ],
            )
        ],
    )


def test_question_set_v7_includes_is_risk_or_scenario_noul_criteria() -> None:
    assert QUESTION_SET_VERSION == "decision-question-set-v7"
    assert "is_risk_or_scenario" in SUBTYPE_NOUL_CRITERIA
    by_id = {q.question_id: q for q in question_templates()}
    assert by_id["is_risk_or_scenario"].noul_criteria is not None
    assert "baseline view" in by_id["is_risk_or_scenario"].noul_criteria["false"]


def test_fit_isotonic_calibration_and_apply_to_shadow_artifact(tmp_path: Path) -> None:
    # Synthetic overconfident Jev samples: raw 0.9 is right ~70% of the time, raw 0.5 right ~50%.
    records = [
        ("is_risk_or_scenario", 0.55, i < 5) for i in range(10)
    ] + [
        ("is_risk_or_scenario", 0.90, i < 7) for i in range(10)
    ]
    cal_artifact = fit_calibration_artifact(
        records,
        calibration_version="jev-cal-v1",
        provider="jev",
        model_version="jev-1.13.0",
        question_set_version=QUESTION_SET_VERSION,
        num_bins=5,
        min_samples_per_question=10,
    )
    cal_path = tmp_path / "decision_calibration.json"
    cal_path.write_text(cal_artifact.model_dump_json(indent=2), encoding="utf-8")

    calibrator = DecisionCalibrator.from_path(cal_path)
    assert calibrator is not None
    out = calibrator.calibrate_artifact(_sample_shadow())

    risk_dist = out.units[0].results[0].distribution
    assert risk_dist is not None
    assert risk_dist.raw_probability == 0.9
    assert risk_dist.calibrated_probability == 0.7
    assert risk_dist.calibration_method == "isotonic_bins"
    assert risk_dist.calibration_version == "jev-cal-v1"

    # Unfitted question stays uncalibrated (None).
    st_dist = out.units[0].results[1].distribution
    assert st_dist is not None
    assert st_dist.calibrated_probability is None


def test_platt_calibration_and_compatibility_guard() -> None:
    cal = DecisionCalibrator(
        DecisionCalibrationArtifact(
            calibration_version="platt-v1",
            provider="jev",
            model_version="jev-1.13.0",
            curves={
                "statement_type": QuestionCalibrationCurve(
                    method="platt", slope=0.5, intercept=0.0, sample_count=50
                )
            },
        )
    )
    # Matching model calibrates cleanly; different model is left untouched.
    matched = cal.calibrate_artifact(_sample_shadow())
    st_dist = matched.units[0].results[1].distribution
    assert st_dist is not None
    assert st_dist.calibrated_probability is not None
    assert 0.5 < st_dist.calibrated_probability < 0.85

    mismatched = cal.calibrate_artifact(_sample_shadow(model_version="jev-2.0.0"))
    assert mismatched.units[0].results[1].distribution is not None
    assert mismatched.units[0].results[1].distribution.calibrated_probability is None
    assert DecisionCalibrator.from_path(Path("/nonexistent/cal.json")) is None
