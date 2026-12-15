"""Tests for runtime shadow decision-model classification in AnalyzeDocumentPipeline."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from research_analysis_layer.config import Settings
from research_analysis_layer.db.analysis_store import AnalysisStore
from research_analysis_layer.db.postgres_compat import returning_column_for_insert
from research_analysis_layer.evals.decision_real_units import EXCLUSION_RULES_VERSION
from research_analysis_layer.models import (
    AnalysisChunkDraft,
    AssertionDraft,
    EvidenceUnitDraft,
)
from research_analysis_layer.models.assertion_models import normalize_text
from research_analysis_layer.pipelines.analyze_document import AnalyzeDocumentPipeline
from research_analysis_layer.services.decision_shadow import DecisionShadowRunner
from research_analysis_layer.services.fake_decision_model import FakeDecisionModel
from research_analysis_layer.services.jev_transport import JevBudgetExhausted


def _make_document(research_id: int = 7, doc_hash: str = "a" * 64) -> SimpleNamespace:
    return SimpleNamespace(
        ready_for_analysis=True,
        research_id=research_id,
        document_hash=doc_hash,
        file_id=f"file-{research_id}",
        document=SimpleNamespace(
            source="Goldman Sachs",
            source_date="2026-09-21",
            document_name="us_rates_note.pdf",
            title="US Rates Outlook",
            document_title="US Rates Outlook",
        ),
    )


def _draft(chunk_order: int, assertion_order: int, text: str, assertion_type: str = "forecast") -> AssertionDraft:
    return AssertionDraft(
        chunk_order=chunk_order,
        assertion_order=assertion_order,
        assertion_type=assertion_type,
        text=text,
        normalized_text=normalize_text(text),
        summary_text=text[:80],
    )


def test_decision_shadow_runner_filters_units_and_persists_to_store_and_sidecar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = AnalysisStore(tmp_path / "analysis.db")
    artifact_dir = tmp_path / "sidecars"
    runner = DecisionShadowRunner(
        decision_model=FakeDecisionModel(),
        store=store,
        batch_size=4,
        artifact_dir=artifact_dir,
    )

    doc = _make_document()
    chunks = [
        AnalysisChunkDraft(
            chunk_order=1,
            chunk_type="retrieval_chunk",
            title="Rates View",
            text="Rates View text",
            section_name="Macro / Rates",
        ),
        AnalysisChunkDraft(
            chunk_order=2,
            chunk_type="retrieval_chunk",
            title="Disclosures",
            text="Disclosures text",
            section_name="Disclosures",
        ),
    ]
    kept_sentence = (
        "We expect core CPI to moderate toward 2.4% by year-end as shelter inflation cools."
    )
    assertions = [
        # Chunk title prefix should be stripped and unit kept.
        _draft(1, 1, f"Rates View: {kept_sentence}", "forecast"),
        # Layout exhibit caption should be excluded by v3 rules.
        _draft(1, 2, "Exhibit 1: Historical 10y Treasury yield decomposition and spreads over 2015-2026", "observation"),
        # Too short (<40 chars) should be excluded.
        _draft(1, 3, "Short fragment.", "observation"),
        # Boilerplate disclosure should be excluded.
        _draft(2, 1, "This material is for your reference only and past performance is not indicative of future results.", "observation"),
    ]

    artifact = runner.run_for_document(
        run_id=12,
        analysis_version="argmap-v1",
        document=doc,
        chunks=chunks,
        assertions=assertions,
    )

    assert artifact is not None
    assert len(artifact.units) == 1
    assert artifact.units[0].source_text == kept_sentence
    assert artifact.units[0].unit_id == "chunk-1:assertion-1"
    assert runner.stats.runs_total == 1
    assert runner.stats.failures_total == 0
    assert runner.stats.units_classified_total == 1
    assert runner.stats.units_excluded_total == 3

    rows = store.list_shadow_decision_classifications(research_id=7)
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "fake"
    assert row["exclusion_rules_version"] == EXCLUSION_RULES_VERSION
    assert row["unit_count"] == 1
    assert row["excluded_unit_count"] == 3
    payload = json.loads(row["payload_json"])
    assert len(payload["units"]) == 1
    assert payload["units"][0]["source_text"] == kept_sentence

    summary = store.get_shadow_decision_summary()
    assert summary["row_count"] == 1
    assert summary["document_count"] == 1
    assert summary["total_units"] == 1
    assert summary["total_excluded_units"] == 3

    sidecars = list(artifact_dir.glob("decision_shadow_*.json"))
    assert len(sidecars) == 1

    err_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert any(event["event"] == "decision_shadow_complete" and event["unit_count"] == 1 for event in err_lines)


def test_decision_shadow_runner_absorbs_budget_error_and_never_fails_pipeline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = AnalysisStore(tmp_path / "analysis.db")

    class FailingModel:
        def metadata(self):
            return FakeDecisionModel().metadata()

        def classify_batch(self, batch):
            raise JevBudgetExhausted("request cap reached")

    runner = DecisionShadowRunner(
        decision_model=FailingModel(),  # type: ignore[arg-type]
        store=store,
    )

    chunk = AnalysisChunkDraft(
        chunk_order=1,
        chunk_type="retrieval_chunk",
        title="Macro",
        text="We expect two 25bp cuts in H2 2026 as labor demand softens across services.",
    )
    evidence = EvidenceUnitDraft(
        chunk_order=1,
        evidence_order=1,
        evidence_type="excerpt",
        text=chunk.text,
    )
    assertion = _draft(1, 1, chunk.text)

    store_mock = MagicMock()
    pipeline = AnalyzeDocumentPipeline(
        store=store_mock,
        chunker=MagicMock(chunk_document=MagicMock(return_value=[chunk])),
        evidence_builder=MagicMock(build_evidence=MagicMock(return_value=[evidence])),
        assertion_extractor=MagicMock(extract=MagicMock(return_value=[assertion])),
        resolver=MagicMock(
            resolve_nodes=MagicMock(return_value=[]),
            resolve_edges=MagicMock(return_value=[]),
        ),
        graph_updater=MagicMock(
            apply_resolutions=MagicMock(
                return_value=SimpleNamespace(
                    node_upsert_count=0,
                    edge_upsert_count=0,
                    open_question_count=0,
                )
            )
        ),
        lifecycle_service=MagicMock(),
        quality_reviewer=MagicMock(
            review=MagicMock(return_value=MagicMock(passed=True, score=0.95, blocking_issues=[])),
            to_json=MagicMock(return_value="{}"),
        ),
        analysis_version="argmap-v1",
        round_executor=None,
        decision_shadow_runner=runner,
    )

    result = pipeline.run(run_id=9, parser_updated_at=None, document=_make_document(), skip_agents=True)

    assert result.status == "success"
    assert runner.stats.failures_total == 1
    assert runner.stats.runs_total == 0
    store_mock.replace_document_analysis.assert_called_once()
    store_mock.set_document_analysis_version.assert_called_once()
    err_lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert any(event["event"] == "decision_shadow_failed" for event in err_lines)


def test_postgres_compat_skips_returning_id_for_shadow_decision_classifications() -> None:
    sql = """
        INSERT INTO shadow_decision_classifications (
            research_id, document_hash, analysis_version, run_id,
            provider, model_version, question_set_version,
            adapter_version, exclusion_rules_version, payload_json, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """
    assert returning_column_for_insert(sql) is None


def test_config_defaults_decision_shadow_off_and_validates_values() -> None:
    env = {"NEXUS_DATABASE_URL": "postgresql://nexus:nexus@localhost:5432/nexus"}
    with patch.dict(os.environ, env, clear=False):
        os.environ.pop("RESEARCH_ANALYST_DECISION_SHADOW_MODE", None)
        os.environ.pop("DECISION_SHADOW_MODE", None)
        settings = Settings.from_env()
    assert settings.decision_shadow_mode == "off"
    assert settings.decision_shadow_batch_size == 8
    assert not any("decision_shadow" in err for err in settings.validate())

    with patch.dict(
        os.environ,
        {
            **env,
            "RESEARCH_ANALYST_DECISION_SHADOW_MODE": "live",
            "RESEARCH_ANALYST_DECISION_SHADOW_BATCH_SIZE": "0",
        },
        clear=False,
    ):
        bad = Settings.from_env()
    errors = bad.validate()
    assert any("invalid decision_shadow_mode" in err for err in errors)
    assert any("invalid decision_shadow_batch_size" in err for err in errors)
