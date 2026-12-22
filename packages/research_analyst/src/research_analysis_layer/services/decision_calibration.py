"""Optional runtime probability calibration for shadow decision classifications.

Calibration artifacts are versioned JSON files fitted offline from human-scored
shadow runs. When configured via ``RESEARCH_ANALYST_DECISION_CALIBRATION_PATH``,
``DecisionShadowRunner`` populates ``calibrated_probability``,
``calibration_method``, and ``calibration_version`` on each matching
``AnswerDistribution`` without modifying raw provider probabilities.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Iterable, Literal, Sequence

from pydantic import BaseModel, Field, model_validator

from research_analysis_layer.models.decision_models import (
    AnswerDistribution,
    ShadowClassificationArtifact,
)

CALIBRATION_SCHEMA_VERSION = "decision-calibration-v1"
CalibrationMethod = Literal["platt", "isotonic_bins"]


class CalibrationBin(BaseModel):
    """One monotonic reliability bin mapping raw_probability in [lower, upper]."""

    lower: float = Field(ge=0.0, le=1.0)
    upper: float = Field(ge=0.0, le=1.0)
    calibrated: float = Field(ge=0.0, le=1.0)
    sample_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> CalibrationBin:
        if self.lower > self.upper:
            raise ValueError(f"bin lower {self.lower} exceeds upper {self.upper}")
        return self


class QuestionCalibrationCurve(BaseModel):
    """Per-question calibration mapping from raw_probability -> calibrated_probability."""

    method: CalibrationMethod
    # Platt scaling: sigmoid(slope * logit(p) + intercept)
    slope: float | None = None
    intercept: float | None = None
    # Monotonic bin table (e.g. PAV isotonic regression)
    bins: list[CalibrationBin] = Field(default_factory=list)
    sample_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _validate_method_params(self) -> QuestionCalibrationCurve:
        if self.method == "platt":
            if self.slope is None or self.intercept is None:
                raise ValueError("platt calibration requires slope and intercept")
        elif self.method == "isotonic_bins":
            if not self.bins:
                raise ValueError("isotonic_bins calibration requires non-empty bins")
        return self

    def apply(self, raw_probability: float) -> float:
        p = min(1.0, max(0.0, float(raw_probability)))
        if self.method == "platt":
            assert self.slope is not None and self.intercept is not None
            clipped = min(1.0 - 1e-6, max(1e-6, p))
            logit = math.log(clipped / (1.0 - clipped))
            z = self.slope * logit + self.intercept
            if z >= 0:
                val = 1.0 / (1.0 + math.exp(-z))
            else:
                ez = math.exp(z)
                val = ez / (1.0 + ez)
            return round(min(1.0, max(0.0, val)), 6)

        ordered = sorted(self.bins, key=lambda b: (b.lower, b.upper))
        for idx, b in enumerate(ordered):
            is_last = idx == len(ordered) - 1
            if (b.lower <= p < b.upper) or (is_last and b.lower <= p <= b.upper):
                return round(b.calibrated, 6)
        if p < ordered[0].lower:
            return round(ordered[0].calibrated, 6)
        return round(ordered[-1].calibrated, 6)


class DecisionCalibrationArtifact(BaseModel):
    """Versioned calibration table loaded by DecisionShadowRunner."""

    schema_version: str = CALIBRATION_SCHEMA_VERSION
    calibration_version: str
    provider: str | None = None
    model_version: str | None = None
    question_set_version: str | None = None
    curves: dict[str, QuestionCalibrationCurve] = Field(default_factory=dict)


class DecisionCalibrator:
    """Apply a versioned calibration artifact to shadow decision artifacts."""

    def __init__(self, artifact: DecisionCalibrationArtifact) -> None:
        self.artifact = artifact

    @classmethod
    def from_path(cls, path: Path | str | None) -> DecisionCalibrator | None:
        if path is None:
            return None
        resolved = Path(path)
        if not resolved.exists() or not resolved.is_file():
            return None
        raw = json.loads(resolved.read_text(encoding="utf-8"))
        return cls(DecisionCalibrationArtifact.model_validate(raw))

    def is_compatible(self, shadow: ShadowClassificationArtifact) -> bool:
        art = self.artifact
        if art.provider and art.provider != shadow.provider:
            return False
        if art.model_version and art.model_version != shadow.model_version:
            return False
        if (
            art.question_set_version
            and art.question_set_version != shadow.question_set_version
        ):
            return False
        return True

    def calibrate_distribution(
        self,
        question_id: str,
        distribution: AnswerDistribution | None,
    ) -> AnswerDistribution | None:
        if distribution is None or distribution.raw_probability is None:
            return distribution
        curve = self.artifact.curves.get(question_id)
        if curve is None:
            return distribution
        return distribution.model_copy(
            update={
                "calibrated_probability": curve.apply(distribution.raw_probability),
                "calibration_method": curve.method,
                "calibration_version": self.artifact.calibration_version,
            }
        )

    def calibrate_artifact(
        self,
        shadow: ShadowClassificationArtifact,
    ) -> ShadowClassificationArtifact:
        """Return a copy of ``shadow`` with calibrated_probability populated."""
        if not self.is_compatible(shadow):
            return shadow
        calibrated_units = []
        for unit in shadow.units:
            calibrated_results = [
                result.model_copy(
                    update={
                        "distribution": self.calibrate_distribution(
                            result.question_id, result.distribution
                        )
                    }
                )
                for result in unit.results
            ]
            calibrated_units.append(
                unit.model_copy(update={"results": calibrated_results})
            )
        return shadow.model_copy(update={"units": calibrated_units})


def fit_isotonic_bins(
    samples: Sequence[tuple[float, bool]],
    *,
    num_bins: int = 5,
    min_samples: int = 10,
) -> QuestionCalibrationCurve | None:
    """Fit a monotonic PAV isotonic bin curve from (raw_probability, is_correct) pairs."""
    if len(samples) < min_samples or num_bins < 1:
        return None
    width = 1.0 / num_bins
    # Group samples into equal-width raw probability buckets, then pool adjacent
    # violators so empirical accuracy is guaranteed non-decreasing in raw prob.
    blocks: list[dict[str, float | int]] = []
    for idx in range(num_bins):
        lo = round(idx * width, 6)
        hi = 1.0 if idx == num_bins - 1 else round((idx + 1) * width, 6)
        bucket = [
            1.0 if ok else 0.0
            for prob, ok in samples
            if (lo <= prob < hi) or (idx == num_bins - 1 and lo <= prob <= hi)
        ]
        if not bucket:
            continue
        blocks.append(
            {
                "lower": lo,
                "upper": hi,
                "sum_y": sum(bucket),
                "count": len(bucket),
            }
        )
    if not blocks:
        return None

    # Pool-Adjacent-Violators (PAV) enforcement of monotonicity.
    merged: list[dict[str, float | int]] = []
    for block in blocks:
        merged.append(block)
        while len(merged) >= 2:
            prev = merged[-2]
            curr = merged[-1]
            prev_mean = float(prev["sum_y"]) / int(prev["count"])
            curr_mean = float(curr["sum_y"]) / int(curr["count"])
            if prev_mean <= curr_mean:
                break
            merged[-2] = {
                "lower": prev["lower"],
                "upper": curr["upper"],
                "sum_y": float(prev["sum_y"]) + float(curr["sum_y"]),
                "count": int(prev["count"]) + int(curr["count"]),
            }
            merged.pop()

    # Expand contiguous coverage across [0.0, 1.0] without gaps.
    bins: list[CalibrationBin] = []
    for idx, blk in enumerate(merged):
        lo = 0.0 if idx == 0 else float(merged[idx - 1]["upper"])
        hi = 1.0 if idx == len(merged) - 1 else float(blk["upper"])
        count = int(blk["count"])
        cal = round(float(blk["sum_y"]) / count, 6)
        bins.append(
            CalibrationBin(lower=lo, upper=hi, calibrated=cal, sample_count=count)
        )
    return QuestionCalibrationCurve(
        method="isotonic_bins",
        bins=bins,
        sample_count=len(samples),
    )


def fit_calibration_artifact(
    records: Iterable[tuple[str, float, bool]],
    *,
    calibration_version: str,
    provider: str | None = None,
    model_version: str | None = None,
    question_set_version: str | None = None,
    num_bins: int = 5,
    min_samples_per_question: int = 10,
) -> DecisionCalibrationArtifact:
    """Fit per-question isotonic bin curves from (question_id, raw_prob, is_correct)."""
    grouped: dict[str, list[tuple[float, bool]]] = {}
    for qid, raw_prob, is_correct in records:
        grouped.setdefault(str(qid), []).append((float(raw_prob), bool(is_correct)))

    curves: dict[str, QuestionCalibrationCurve] = {}
    for qid, samples in sorted(grouped.items()):
        curve = fit_isotonic_bins(
            samples, num_bins=num_bins, min_samples=min_samples_per_question
        )
        if curve is not None:
            curves[qid] = curve

    return DecisionCalibrationArtifact(
        calibration_version=calibration_version,
        provider=provider,
        model_version=model_version,
        question_set_version=question_set_version,
        curves=curves,
    )


__all__ = [
    "CALIBRATION_SCHEMA_VERSION",
    "CalibrationBin",
    "DecisionCalibrationArtifact",
    "DecisionCalibrator",
    "QuestionCalibrationCurve",
    "fit_calibration_artifact",
    "fit_isotonic_bins",
]
