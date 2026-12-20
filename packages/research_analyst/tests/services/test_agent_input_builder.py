"""Tests for AgentInputBuilder payload caps and compact serialization."""

from __future__ import annotations

import json

from research_analysis_layer.models import (
    AnalysisChunkDraft,
    AssertionDraft,
    EvidenceUnitDraft,
    HydratedParsedDocument,
    ParsedDocument,
)
from research_analysis_layer.services.agent_input_builder import AgentInputBuilder


def _make_document() -> HydratedParsedDocument:
    return HydratedParsedDocument(
        document=ParsedDocument(
            id=2112,
            document_name="2026-12-11_Barclays_Rates_Weekly.pdf",
            source="Barclays",
            source_date="2026-12-11",
            document_hash="hash-2112",
            parsed_data={"full_text": "x" * 100_000},
        ),
        themes=[],
        file_id="file-2112",
    )


def test_agent_input_builder_caps_large_weekly_evidence_and_assertions() -> None:
    document = _make_document()
    chunks = [
        AnalysisChunkDraft(
            chunk_order=chunk_order,
            chunk_type="retrieval_chunk",
            title=f"Section {chunk_order}",
            text=f"Chunk {chunk_order} body text discussing rates and inflation.",
            span_keys=[f"span:2112:{chunk_order}:{idx}" for idx in range(1, 56)],
            retrieval_chunk_key=f"rc:{chunk_order}",
        )
        for chunk_order in range(1, 20)
    ]

    evidence_units: list[EvidenceUnitDraft] = []
    for chunk in chunks:
        # First 5 spans are tiny table/header fragments; later spans are substantive.
        for order in range(1, 56):
            text = (
                f"Fig {order}"
                if order <= 5
                else f"Substantive evidence {order} for chunk {chunk.chunk_order} on 2s10s curve flattening and core PCE."
            )
            evidence_units.append(
                EvidenceUnitDraft(
                    chunk_order=chunk.chunk_order,
                    evidence_order=order,
                    evidence_type="span",
                    text=text,
                    normalized_text=text.lower(),
                    page_ref=str(chunk.chunk_order),
                    source_ref={
                        "chunk_order": chunk.chunk_order,
                        "span_key": f"span:2112:{chunk.chunk_order}:{order}",
                        "retrieval_chunk_key": chunk.retrieval_chunk_key,
                    },
                )
            )

    assertions = [
        AssertionDraft(
            chunk_order=chunk.chunk_order,
            assertion_order=idx,
            assertion_type="claim",
            text=f"Barclays expects higher terminal rates in section {chunk.chunk_order} item {idx}.",
            normalized_text=f"barclays expects higher terminal rates in section {chunk.chunk_order} item {idx}.",
            summary_text=f"Barclays expects higher terminal rates in section {chunk.chunk_order} item {idx}.",
            polarity="positive",
            confidence_label="high",
            extraction_confidence="high",
            time_horizon="months",
        )
        for chunk in chunks
        for idx in range(1, 7)
    ]

    assert len(evidence_units) == 1045
    assert len(assertions) == 114

    builder = AgentInputBuilder()
    payload = builder.build(
        agent_type="synthetic",
        document=document,
        chunks=chunks,
        evidence_units=evidence_units,
        assertions=assertions,
    )

    det = payload["deterministic_analysis"]
    assert len(det["chunks"]) == 19
    assert len(det["evidence_units"]) == 60
    assert len(det["assertions"]) == 80

    # Every chunk in the 19-chunk weekly gets represented in evidence_units (3-4 each).
    ev_chunks = {u["chunk_order"] for u in det["evidence_units"]}
    assert ev_chunks == set(range(1, 20))

    # Substantive spans (>= 25 chars) were preferred over short "Fig N" headers.
    assert all(len(u["text"]) >= 25 for u in det["evidence_units"])
    # Redundant normalized_text is omitted.
    assert all(u["normalized_text"] is None for u in det["evidence_units"])
    # Duplicate summary_text matching text is omitted.
    assert all(a["summary_text"] is None for a in det["assertions"])

    # Every chunk's span_keys is bounded and retains span_keys referenced by its kept evidence.
    chunk_by_order = {c["chunk_order"]: c for c in det["chunks"]}
    for chunk in det["chunks"]:
        assert len(chunk["span_keys"]) <= 8
    for unit in det["evidence_units"]:
        span_key = unit["source_ref"]["span_key"]
        assert span_key in chunk_by_order[unit["chunk_order"]]["span_keys"]

    # Compact wire serialization drops None values and stays well bounded.
    # (Without caps, 1,045 evidence units + 114 assertions was >650k chars.)
    messages = builder.to_messages({"base": payload})
    wire_text = messages[0]["content"][0]["text"]
    assert len(wire_text) < 70_000
    wire_obj = json.loads(wire_text)
    assert "normalized_text" not in wire_obj["deterministic_analysis"]["evidence_units"][0]
    assert "summary_text" not in wire_obj["deterministic_analysis"]["assertions"][0]


def test_agent_input_builder_preserves_small_document_items_and_distinct_summary() -> None:
    document = _make_document()
    chunks = [
        AnalysisChunkDraft(
            chunk_order=1,
            chunk_type="retrieval_chunk",
            title="Overview",
            text="Short note body.",
            span_keys=["span:1:1", "span:1:2"],
        )
    ]
    evidence_units = [
        EvidenceUnitDraft(
            chunk_order=1,
            evidence_order=1,
            evidence_type="span",
            text="Short",
            normalized_text="short",
            source_ref={"chunk_order": 1, "span_key": "span:1:1"},
        ),
        EvidenceUnitDraft(
            chunk_order=1,
            evidence_order=2,
            evidence_type="span",
            text="Another short line",
            normalized_text="another short line",
            source_ref={"chunk_order": 1, "span_key": "span:1:2"},
        ),
    ]
    assertions = [
        AssertionDraft(
            chunk_order=1,
            assertion_order=1,
            assertion_type="forecast",
            text="Full detailed forecast sentence for Q4 core CPI.",
            normalized_text="full detailed forecast sentence for q4 core cpi.",
            summary_text="Q4 core CPI forecast",
            polarity="positive",
            confidence_label="medium",
            extraction_confidence="medium",
            time_horizon="months",
        )
    ]

    payload = AgentInputBuilder().build(
        agent_type="thesis",
        document=document,
        chunks=chunks,
        evidence_units=evidence_units,
        assertions=assertions,
    )
    det = payload["deterministic_analysis"]
    assert [u["evidence_order"] for u in det["evidence_units"]] == [1, 2]
    assert det["assertions"][0]["summary_text"] == "Q4 core CPI forecast"
