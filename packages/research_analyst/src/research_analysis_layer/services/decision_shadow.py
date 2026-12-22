"""Runtime shadow runner for provider-neutral decision-model classification.

Runs alongside ``AnalyzeDocumentPipeline`` when
``RESEARCH_ANALYST_DECISION_SHADOW_MODE=shadow``. Never mutates canonical
``DocumentAnalysis``, ``argument_map``, or dispatcher payloads, and absorbs
provider/budget failures so a decision-model outage never fails document
analysis.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from pathlib import Path
import sys
from typing import Any, Sequence

from research_analysis_layer.evals.decision_artifacts import write_shadow_artifact
from research_analysis_layer.evals.decision_classifier import (
    ShadowDecisionClassifier,
    assertion_unit_id,
)
from research_analysis_layer.evals.decision_real_units import (
    EXCLUSION_RULES_VERSION,
    RealAssertionRow,
    prepare_units,
    to_assertion_drafts,
)
from research_analysis_layer.models.decision_models import (
    QUESTION_SET_VERSION,
    ShadowClassificationArtifact,
)
from research_analysis_layer.services.decision_calibration import DecisionCalibrator
from research_analysis_layer.services.decision_model import DecisionModel

logger = logging.getLogger(__name__)


@dataclass
class DecisionShadowStats:
    """Per-process observability counters for shadow decision classification."""

    runs_total: int = 0
    failures_total: int = 0
    units_classified_total: int = 0
    units_excluded_total: int = 0
    incomplete_batches_total: int = 0
    permanent_errors_total: int = 0


def _strip_chunk_title_prefix(text: str, title: str | None) -> str:
    if not title:
        return text
    prefix = f"{title.strip()}: "
    if prefix != ": " and text.startswith(prefix) and len(text) > len(prefix):
        return text[len(prefix) :]
    return text


def _document_meta(document: Any) -> dict[str, Any]:
    inner = getattr(document, "document", None)
    return {
        "research_id": getattr(document, "research_id", None),
        "document_hash": getattr(document, "document_hash", None) or "",
        "file_id": getattr(document, "file_id", None),
        "source": getattr(inner, "source", None),
        "source_date": getattr(inner, "source_date", None),
        "document_name": getattr(inner, "document_name", None),
        "title": getattr(inner, "title", None) or getattr(inner, "document_title", None),
    }


def _document_key(document: Any) -> str:
    file_id = getattr(document, "file_id", None)
    if file_id:
        return f"file:{file_id}"
    research_id = getattr(document, "research_id", None)
    return f"research-{research_id}" if research_id is not None else "unknown"


class DecisionShadowRunner:
    """Run provider-neutral shadow classification over a document's assertions."""

    def __init__(
        self,
        *,
        decision_model: DecisionModel,
        store: Any,
        batch_size: int = 8,
        question_set_version: str = QUESTION_SET_VERSION,
        artifact_dir: Path | None = None,
        calibrator: DecisionCalibrator | None = None,
    ) -> None:
        self.decision_model = decision_model
        self.store = store
        self.batch_size = batch_size
        self.question_set_version = question_set_version
        self.artifact_dir = artifact_dir
        self.calibrator = calibrator
        self.stats = DecisionShadowStats()
        self._classifier = ShadowDecisionClassifier(
            decision_model,
            batch_size=batch_size,
            question_set_version=question_set_version,
        )

    def run_for_document(
        self,
        *,
        run_id: int,
        analysis_version: str,
        document: Any,
        chunks: Sequence[Any],
        assertions: Sequence[Any],
    ) -> ShadowClassificationArtifact | None:
        """Classify filtered document assertions in shadow mode.

        Errors are logged, counted, and absorbed so canonical analysis is never
        blocked by a decision-model failure or budget stop.
        """
        meta = _document_meta(document)
        research_id = int(meta["research_id"])
        document_hash = str(meta["document_hash"] or "")
        doc_key = _document_key(document)

        try:
            chunk_title_by_order: dict[int, str] = {}
            section_by_order: dict[int, str] = {}
            for chunk in chunks:
                order = int(getattr(chunk, "chunk_order", 0))
                title = str(getattr(chunk, "title", "") or "").strip()
                section = str(getattr(chunk, "section_name", "") or "").strip()
                if title:
                    chunk_title_by_order[order] = title
                if section or title:
                    section_by_order[order] = section or title

            rows: list[RealAssertionRow] = []
            for idx, assertion in enumerate(assertions, start=1):
                chunk_order = int(getattr(assertion, "chunk_order", 0))
                assertion_order = int(getattr(assertion, "assertion_order", idx))
                raw_text = str(
                    getattr(assertion, "text", None)
                    or getattr(assertion, "summary_text", None)
                    or ""
                )
                cleaned_text = _strip_chunk_title_prefix(
                    raw_text, chunk_title_by_order.get(chunk_order)
                )
                rows.append(
                    RealAssertionRow(
                        assertion_id=idx,
                        research_id=research_id,
                        document_hash=document_hash,
                        chunk_order=chunk_order,
                        assertion_order=assertion_order,
                        assertion_type=str(
                            getattr(assertion, "assertion_type", "unknown") or "unknown"
                        ),
                        text=cleaned_text,
                    )
                )

            kept, excluded = prepare_units(rows)
            kept_drafts = to_assertion_drafts(kept)
            section_context_by_unit: dict[str, str] = {}
            provenance_by_unit: dict[str, dict[str, Any]] = {}
            for draft in kept_drafts:
                uid = assertion_unit_id(draft)
                section = section_by_order.get(draft.chunk_order)
                if section:
                    section_context_by_unit[uid] = section
                provenance_by_unit[uid] = {
                    "research_id": research_id,
                    "document_hash": document_hash,
                    "file_id": meta["file_id"],
                    "source": meta["source"],
                    "source_date": meta["source_date"],
                    "exclusion_rules_version": EXCLUSION_RULES_VERSION,
                }

            shared_context_parts = [
                f"{label}: {value}"
                for label, value in (
                    ("Source", meta["source"]),
                    ("Date", meta["source_date"]),
                    ("Title", meta["title"] or meta["document_name"]),
                )
                if value
            ]
            artifact = self._classifier.classify_assertions(
                kept_drafts,
                document_key=doc_key,
                document_hash=document_hash,
                shared_context=" | ".join(shared_context_parts),
                provenance_by_unit=provenance_by_unit,
                section_context_by_unit=section_context_by_unit,
                source_metadata={
                    "research_id": research_id,
                    "document_hash": document_hash,
                    "exclusion_rules_version": EXCLUSION_RULES_VERSION,
                    "excluded_unit_count": len(excluded),
                },
            )

            if self.calibrator is not None:
                artifact = self.calibrator.calibrate_artifact(artifact)

            question_set_hash = (
                artifact.question_set.content_hash
                if artifact.question_set is not None
                else None
            )
            self.store.write_shadow_decision_classification(
                research_id=research_id,
                document_hash=document_hash,
                analysis_version=analysis_version,
                run_id=str(run_id),
                provider=artifact.provider,
                model_version=artifact.model_version,
                question_set_version=artifact.question_set_version,
                document_key=artifact.document_key,
                adapter_version=artifact.adapter_version,
                question_set_hash=question_set_hash,
                exclusion_rules_version=EXCLUSION_RULES_VERSION,
                unit_count=len(artifact.units),
                excluded_unit_count=len(excluded),
                incomplete_batch_count=artifact.incomplete_batch_count,
                permanent_error_count=artifact.permanent_error_count,
                total_latency_ms=artifact.total_latency_ms,
                payload_json=artifact.model_dump_json(),
            )
            if self.artifact_dir is not None:
                write_shadow_artifact(artifact, self.artifact_dir)

            self.stats.runs_total += 1
            self.stats.units_classified_total += len(artifact.units)
            self.stats.units_excluded_total += len(excluded)
            self.stats.incomplete_batches_total += artifact.incomplete_batch_count
            self.stats.permanent_errors_total += artifact.permanent_error_count
            self._emit_log(
                {
                    "event": "decision_shadow_complete",
                    "research_id": research_id,
                    "document_hash": document_hash,
                    "provider": artifact.provider,
                    "model_version": artifact.model_version,
                    "question_set_version": artifact.question_set_version,
                    "unit_count": len(artifact.units),
                    "excluded_unit_count": len(excluded),
                    "incomplete_batch_count": artifact.incomplete_batch_count,
                    "permanent_error_count": artifact.permanent_error_count,
                    "total_latency_ms": round(artifact.total_latency_ms, 2),
                }
            )
            return artifact
        except Exception as exc:
            logger.exception(
                "Shadow decision classification failed for research_id=%s — absorbing",
                research_id,
            )
            self.stats.failures_total += 1
            self._emit_log(
                {
                    "event": "decision_shadow_failed",
                    "research_id": research_id,
                    "document_hash": document_hash,
                    "error_type": exc.__class__.__name__,
                    "error": str(exc)[:300],
                }
            )
            return None

    @staticmethod
    def _emit_log(payload: dict[str, Any]) -> None:
        sys.stderr.write(json.dumps(payload, sort_keys=True) + "\n")
