"""Tests that cron watermarks are isolated from manual reprocess/backfill runs."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from research_analysis_layer.config import Settings
from research_analysis_layer.db.analysis_store import AnalysisStore
from research_analysis_layer.models import ParserStateRecord
from research_analysis_layer.pipelines.run_batch import RunBatchPipeline


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        analysis_db_url=f"sqlite:///{tmp_path / 'analysis.db'}",
        parsed_db_url="",
        parsed_db_key="",
        parsed_database_url="postgresql://nexus:nexus@localhost:5432/nexus",
        calendar_db_url="",
        calendar_db_key="",
        calendar_database_url="postgresql://nexus:nexus@localhost:5432/nexus",
        calendar_match_source="economic_events",
        calendar_source_name="economic_events",
        state_db_path=tmp_path / "state.db",
        batch_size=10,
        cron_mode_enabled=True,
        analysis_version="argmap-v1",
        chunker_version="v1",
        assertion_extractor_version="v1",
        resolver_version="v1",
        request_timeout_seconds=30,
        min_full_text_chars=500,
        min_quality_score=0.6,
        min_usable_theme_ratio=0.6,
        backfill_require_warning_free=True,
    )


def test_get_latest_successful_watermark_ignores_non_cron_runs(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AnalysisStore(tmp_path / "analysis.db")

    cron_run = store.create_run(
        run_type="cron",
        trigger_source="state.db",
        settings=settings,
    )
    cron_wm = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    store.finalize_run(cron_run.id, selected_watermark=cron_wm)

    # Even if a manual run records a watermark later, cron lookup must ignore it.
    manual_run = store.create_run(
        run_type="manual_reprocess",
        trigger_source="manual",
        settings=settings,
    )
    store.finalize_run(
        manual_run.id,
        selected_watermark=datetime(2026, 9, 1, 0, 0, tzinfo=UTC),
    )

    backfill_run = store.create_run(
        run_type="manual_backfill",
        trigger_source="parsed_research",
        settings=settings,
    )
    store.finalize_run(
        backfill_run.id,
        selected_watermark=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
    )

    assert store.get_latest_successful_watermark() == cron_wm


def test_manual_runs_do_not_persist_selected_watermark(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = AnalysisStore(tmp_path / "analysis.db")

    class StubHydrator:
        def hydrate_from_state(self, state_row):
            return None

    class StubSelector:
        def decide(self, *, state_record, document, store, analysis_version):
            return SimpleNamespace(
                file_id=state_record.file_id,
                file_name=state_record.file_name,
                selected=False,
                status="skipped_duplicate",
                reason="already_analyzed",
                research_id=None,
                document_hash=None,
            )

    pipeline = RunBatchPipeline(
        settings=settings,
        state_reader=SimpleNamespace(),
        parsed_db_client=SimpleNamespace(),
        calendar_db_client=SimpleNamespace(),
        store=store,
        selector=StubSelector(),
        hydrator=StubHydrator(),
        analyze_document=SimpleNamespace(),
        quality_reviewer=SimpleNamespace(),
    )

    cron_time = datetime(2026, 10, 5, 8, 0, tzinfo=UTC)
    manual_time = datetime(2026, 11, 10, 8, 0, tzinfo=UTC)
    row_cron = ParserStateRecord(
        file_id="f-cron",
        file_name="a.pdf",
        status="completed",
        created_at=cron_time,
        updated_at=cron_time,
    )
    row_manual = ParserStateRecord(
        file_id="f-manual",
        file_name="b.pdf",
        status="completed",
        created_at=manual_time,
        updated_at=manual_time,
    )

    cron_result = pipeline._run_from_state_rows(
        [row_cron],
        run_type="cron",
        trigger_source="state.db",
    )
    manual_result = pipeline._run_from_state_rows(
        [row_manual],
        run_type="manual_reprocess",
        trigger_source="manual",
    )
    backfill_result = pipeline._run_from_state_rows(
        [row_manual],
        run_type="manual_backfill",
        trigger_source="parsed_research",
    )

    with store._connect() as conn:
        rows = {
            row["id"]: row["selected_watermark"]
            for row in conn.execute("SELECT id, selected_watermark FROM analysis_runs").fetchall()
        }

    assert rows[cron_result.run_id] == cron_time.isoformat()
    assert rows[manual_result.run_id] is None
    assert rows[backfill_result.run_id] is None
    assert store.get_latest_successful_watermark() == cron_time
