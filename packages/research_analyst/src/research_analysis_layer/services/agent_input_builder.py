"""Build bounded JSON payloads for analysis agents."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from dataclasses import asdict, is_dataclass
from typing import Any, TypeVar

T = TypeVar("T")

from research_analysis_layer.models import (
    AnalysisChunkDraft,
    AgentInputAssertion,
    AgentInputChunk,
    AgentInputDocument,
    AgentInputEvidenceUnit,
    AgentInputFigure,
    AgentInputPayload,
    AgentInputTheme,
    AssertionDraft,
    DeterministicAnalysisPayload,
    EvidenceUnitDraft,
    HydratedParsedDocument,
)
from research_analysis_layer.services.figures import figures_for_document
from research_analysis_layer.parsed_payload import (
    full_text as payload_full_text,
    identity_fields,
    legacy_metadata,
)


def _truncate(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 3)].rstrip() + "..."


def _select_balanced(
    items: Sequence[T],
    *,
    chunk_key: Callable[[T], int],
    max_total: int,
    max_per_chunk: int | None = None,
    prefer: Callable[[T], bool] | None = None,
) -> list[T]:
    """Bound per-chunk and total item counts while preserving document order."""
    if not items or max_total <= 0:
        return []
    indexed = list(enumerate(items))
    buckets: dict[int, list[tuple[int, T]]] = {}
    for pair in indexed:
        buckets.setdefault(chunk_key(pair[1]), []).append(pair)

    capped_buckets: list[list[tuple[int, T]]] = []
    for bucket in buckets.values():
        if max_per_chunk is not None and len(bucket) > max_per_chunk:
            if prefer is not None:
                ranked = sorted(
                    bucket,
                    key=lambda pair: (0 if prefer(pair[1]) else 1, pair[0]),
                )
                chosen = sorted(ranked[:max_per_chunk], key=lambda pair: pair[0])
            else:
                chosen = bucket[:max_per_chunk]
            capped_buckets.append(chosen)
        else:
            capped_buckets.append(bucket)

    total = sum(len(bucket) for bucket in capped_buckets)
    if total <= max_total:
        selected = [pair for bucket in capped_buckets for pair in bucket]
    else:
        selected = []
        depth = 0
        while len(selected) < max_total:
            added = False
            for bucket in capped_buckets:
                if depth < len(bucket):
                    selected.append(bucket[depth])
                    added = True
                    if len(selected) >= max_total:
                        break
            if not added:
                break
            depth += 1

    selected.sort(key=lambda pair: pair[0])
    return [item for _idx, item in selected]


class AgentInputBuilder:
    """Create stable, size-bounded input payloads for LLM agents."""

    def __init__(
        self,
        *,
        max_full_text_chars: int = 12000,
        max_theme_context_chars: int = 1200,
        max_excerpt_chars: int = 500,
        max_excerpts_per_theme: int = 3,
        max_chunk_chars: int = 900,
        max_evidence_chars: int = 400,
        max_assertion_chars: int = 500,
        max_chunks: int = 24,
        max_span_keys_per_chunk: int = 8,
        max_evidence_units: int = 60,
        max_evidence_per_chunk: int = 4,
        max_assertions: int = 80,
        max_themes: int = 24,
        max_figures: int = 24,
    ):
        self.max_full_text_chars = max_full_text_chars
        self.max_theme_context_chars = max_theme_context_chars
        self.max_excerpt_chars = max_excerpt_chars
        self.max_excerpts_per_theme = max_excerpts_per_theme
        self.max_chunk_chars = max_chunk_chars
        self.max_evidence_chars = max_evidence_chars
        self.max_assertion_chars = max_assertion_chars
        self.max_chunks = max_chunks
        self.max_span_keys_per_chunk = max_span_keys_per_chunk
        self.max_evidence_units = max_evidence_units
        self.max_evidence_per_chunk = max_evidence_per_chunk
        self.max_assertions = max_assertions
        self.max_themes = max_themes
        self.max_figures = max_figures

    def build(
        self,
        *,
        agent_type: str,
        document: HydratedParsedDocument,
        chunks: list[AnalysisChunkDraft],
        evidence_units: list[EvidenceUnitDraft],
        assertions: list[AssertionDraft],
    ) -> dict[str, object]:
        parsed_data = document.document.parsed_data
        has_span_evidence = bool(
            getattr(document, "retrieval_chunks", None)
            or getattr(document, "spans", None)
        )
        full_text_excerpt = None
        if not has_span_evidence:
            full_text_excerpt = _truncate(
                payload_full_text(parsed_data) or None,
                self.max_full_text_chars,
            )

        selected_chunks = chunks[: self.max_chunks]
        kept_chunk_orders = {chunk.chunk_order for chunk in selected_chunks}
        eligible_evidence = (
            [u for u in evidence_units if u.chunk_order in kept_chunk_orders]
            if kept_chunk_orders
            else evidence_units
        )
        selected_evidence = _select_balanced(
            eligible_evidence,
            chunk_key=lambda unit: unit.chunk_order,
            max_total=self.max_evidence_units,
            max_per_chunk=self.max_evidence_per_chunk,
            prefer=lambda unit: len((unit.text or "").strip()) >= 25,
        )
        selected_assertions = _select_balanced(
            assertions,
            chunk_key=lambda item: item.chunk_order,
            max_total=self.max_assertions,
        )

        prioritized_span_keys: dict[int, list[str]] = {}
        for unit in selected_evidence:
            src = unit.source_ref
            if isinstance(src, dict):
                span_key = src.get("span_key")
                if isinstance(span_key, str) and span_key:
                    bucket = prioritized_span_keys.setdefault(unit.chunk_order, [])
                    if span_key not in bucket:
                        bucket.append(span_key)

        selected_themes = document.themes[: self.max_themes]
        selected_figures = list(figures_for_document(document).values())[
            : self.max_figures
        ]

        payload = AgentInputPayload(
            agent_type=agent_type,
            document=AgentInputDocument(
                research_id=document.research_id,
                file_id=document.file_id,
                document_hash=document.document_hash,
                document_name=document.document.document_name,
                document_title=document.document.document_title,
                source=document.document.source,
                source_date=document.document.source_date,
                publisher=document.document.publisher,
                area=document.document.area,
                region=document.document.region,
                asset_focus=document.document.asset_focus,
                document_link=document.document.document_link,
                trade_count=document.document.trade_count,
                theme_count=document.document.theme_count,
                identity=identity_fields(parsed_data),
                metadata=legacy_metadata(parsed_data),
                full_text_excerpt=full_text_excerpt,
            ),
            themes=[
                AgentInputTheme(
                    theme_id=hydrated.theme.id,
                    theme_key=f"theme-{hydrated.theme.id}",
                    theme_order=hydrated.theme.theme_order,
                    label=hydrated.theme.label,
                    scope=hydrated.theme.scope,
                    primary_category=hydrated.theme.primary_category,
                    relevance=list(hydrated.theme.relevance),
                    classification=hydrated.theme.classification,
                    strength=hydrated.theme.strength,
                    confidence=hydrated.theme.confidence,
                    evidence_count=hydrated.theme.evidence_count,
                    mention_count=hydrated.theme.mention_count,
                    context=_truncate(
                        hydrated.theme.context,
                        self.max_theme_context_chars,
                    )
                    or "",
                    directionality=hydrated.theme.directionality,
                    argument_structure=hydrated.theme.argument_structure,
                    excerpts=[
                        excerpt_text
                        for excerpt_text in (
                            _truncate(excerpt.excerpt_text, self.max_excerpt_chars)
                            for excerpt in hydrated.excerpts[
                                : self.max_excerpts_per_theme
                            ]
                            if excerpt.excerpt_text.strip()
                        )
                        if excerpt_text
                    ],
                )
                for hydrated in selected_themes
            ],
            deterministic_analysis=DeterministicAnalysisPayload(
                chunks=[
                    AgentInputChunk(
                        **self._chunk_dict(
                            chunk,
                            preferred_span_keys=prioritized_span_keys.get(
                                chunk.chunk_order
                            ),
                        )
                    )
                    for chunk in selected_chunks
                ],
                evidence_units=[
                    AgentInputEvidenceUnit(**self._evidence_dict(unit))
                    for unit in selected_evidence
                ],
                assertions=[
                    AgentInputAssertion(**self._assertion_dict(assertion))
                    for assertion in selected_assertions
                ],
                figures=[
                    AgentInputFigure(
                        figure_key=item["figure_key"],
                        label=str(item.get("label") or ""),
                        page=item.get("page") if isinstance(item.get("page"), int) else None,
                        caption=str(item.get("caption") or ""),
                    )
                    for item in selected_figures
                ],
            ),
        )
        return payload.model_dump(mode="python")

    def _chunk_dict(
        self,
        chunk: AnalysisChunkDraft,
        *,
        preferred_span_keys: list[str] | None = None,
    ) -> dict[str, object]:
        span_keys = list(chunk.span_keys)
        if len(span_keys) > self.max_span_keys_per_chunk:
            ordered: list[str] = []
            seen: set[str] = set()
            for key in preferred_span_keys or ():
                if key in span_keys and key not in seen:
                    ordered.append(key)
                    seen.add(key)
            for key in span_keys:
                if key not in seen:
                    ordered.append(key)
                    seen.add(key)
                if len(ordered) >= self.max_span_keys_per_chunk:
                    break
            span_keys = ordered[: self.max_span_keys_per_chunk]
        return {
            "chunk_order": chunk.chunk_order,
            "chunk_key": f"chunk-{chunk.chunk_order}",
            "chunk_type": chunk.chunk_type,
            "title": chunk.title,
            "text": _truncate(chunk.text, self.max_chunk_chars),
            "section_name": chunk.section_name,
            "topic_tags": list(chunk.topic_tags),
            "entity_tags": list(chunk.entity_tags),
            "horizon_tag": chunk.horizon_tag,
            "parser_theme_id": chunk.parser_theme_id,
            "span_keys": span_keys,
            "retrieval_chunk_key": chunk.retrieval_chunk_key,
        }

    def _evidence_dict(self, unit: EvidenceUnitDraft) -> dict[str, object]:
        source_ref = unit.source_ref
        if is_dataclass(source_ref):
            source_ref = asdict(source_ref)
        return {
            "chunk_order": unit.chunk_order,
            "chunk_key": f"chunk-{unit.chunk_order}",
            "evidence_order": unit.evidence_order,
            "evidence_key": (
                f"chunk-{unit.chunk_order}:evidence-{unit.evidence_order}"
            ),
            "evidence_type": unit.evidence_type,
            "text": _truncate(unit.text, self.max_evidence_chars),
            # Omit redundant lowercased duplicate of `text` from LLM input.
            "normalized_text": None,
            "page_ref": unit.page_ref,
            "source_ref": self._json_safe(source_ref),
            "parser_theme_id": unit.parser_theme_id,
        }

    def _assertion_dict(self, assertion: AssertionDraft) -> dict[str, object]:
        text = _truncate(assertion.text, self.max_assertion_chars)
        summary_text = _truncate(assertion.summary_text, self.max_assertion_chars)
        if summary_text == text:
            summary_text = None
        return {
            "chunk_order": assertion.chunk_order,
            "chunk_key": f"chunk-{assertion.chunk_order}",
            "assertion_order": assertion.assertion_order,
            "assertion_key": (
                f"chunk-{assertion.chunk_order}:assertion-{assertion.assertion_order}"
            ),
            "assertion_type": assertion.assertion_type,
            "text": text,
            "summary_text": summary_text,
            "polarity": assertion.polarity,
            "confidence_label": assertion.confidence_label,
            "extraction_confidence": assertion.extraction_confidence,
            "time_horizon": assertion.time_horizon,
            "time_anchor": assertion.time_anchor,
            "condition_text": assertion.condition_text,
            "qualifier_text": assertion.qualifier_text,
            "status": assertion.status,
            "authority_band": assertion.authority_band,
            "subject_text": assertion.subject_text,
            "object_text": assertion.object_text,
        }

    @staticmethod
    def _json_safe(value: Any, *, drop_none: bool = False) -> Any:
        if isinstance(value, datetime):
            return value.isoformat()
        if is_dataclass(value):
            return AgentInputBuilder._json_safe(asdict(value), drop_none=drop_none)
        if isinstance(value, dict):
            return {
                str(key): AgentInputBuilder._json_safe(item, drop_none=drop_none)
                for key, item in value.items()
                if not (drop_none and item is None)
            }
        if isinstance(value, list):
            return [
                AgentInputBuilder._json_safe(item, drop_none=drop_none)
                for item in value
            ]
        return value

    def to_messages(self, input_data: dict[str, Any]) -> list[dict[str, Any]]:
        """Convert merged input data to Anthropic-shaped messages.

        Args:
            input_data: Dict with 'base', 'specialists', etc. from round config

        Returns:
            List of message dicts suitable for Anthropic messages API
        """
        import json

        messages = []

        if "base" in input_data:
            base = self._json_safe(input_data["base"], drop_none=True)
            base_text = json.dumps(
                base, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            )
            messages.append(
                {
                    "role": "user",
                    "content": [{"type": "text", "text": base_text}],
                }
            )

        def _message_text(payload: Any) -> str:
            if hasattr(payload, "model_dump"):
                payload = payload.model_dump(mode="python")
            payload = self._json_safe(payload, drop_none=True)
            return json.dumps(
                payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            )

        for round_name, round_data in input_data.items():
            if round_name == "base" or round_name == "last_result":
                continue
            if isinstance(round_data, list):
                for item in round_data:
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": _message_text(item),
                                }
                            ],
                        }
                    )
            else:
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": _message_text(round_data),
                            }
                        ],
                    }
                )

        if "last_result" in input_data:
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": _message_text(input_data["last_result"]),
                        }
                    ],
                }
            )

        return messages
