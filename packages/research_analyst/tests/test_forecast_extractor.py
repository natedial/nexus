from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from research_analysis_layer.config import Settings
from research_analysis_layer.db.analysis_store import AnalysisStore
from research_analysis_layer.models import (
    AnalysisChunkDraft,
    AssertionDraft,
    EvidenceUnitDraft,
    ForecastExtractionSource,
    HydratedParsedDocument,
    ParsedDocument,
)
from research_analysis_layer.services.forecast_extractor import ForecastExtractor

from settings_factory import make_test_settings


def make_settings(db_path: Path) -> Settings:
    return make_test_settings(
        analysis_db_url=f"sqlite:///{db_path}",
    )


class ForecastExtractorTest(unittest.TestCase):
    def test_extracts_nfp_point_forecast(self) -> None:
        source = ForecastExtractionSource(
            research_id=1,
            file_id="file-1",
            document_hash="hash-1",
            source="Goldman Sachs",
            source_date="2026-03-30",
            document_name="nfp.pdf",
            document_link=None,
            chunk_order=1,
            assertion_order=1,
            assertion_text="Goldman Sachs forecasts +57k jobs in NFP for April 3.",
            summary_text="NFP preview",
            evidence_text="We forecast +57k jobs in NFP for April 3.",
            qualifier_text=None,
            extraction_confidence="medium",
            created_run_id=12,
        )

        candidates = ForecastExtractor().extract(source)

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate.indicator_key, "us_nfp")
        self.assertEqual(candidate.event_name, "Nonfarm Payrolls")
        self.assertEqual(candidate.release_date, "2026-04-03")
        self.assertEqual(candidate.forecast_type, "point")
        self.assertEqual(candidate.forecast_value_numeric, 57000.0)
        self.assertEqual(candidate.forecast_unit, "jobs")
        self.assertEqual(candidate.review_status, "approved")

    def test_skips_unanchored_macro_forecast_language(self) -> None:
        source = ForecastExtractionSource(
            research_id=1,
            file_id="file-1",
            document_hash="hash-1",
            source="Goldman Sachs",
            source_date="2026-03-30",
            document_name="macro.pdf",
            document_link=None,
            chunk_order=1,
            assertion_order=1,
            assertion_text="We raised our unemployment rate and inflation forecasts after the oil shock.",
            summary_text="Oil shock inflation feedback",
            evidence_text="We recently lowered GDP growth and raised our unemployment rate and inflation forecasts.",
            qualifier_text=None,
            extraction_confidence="medium",
            created_run_id=12,
        )

        candidates = ForecastExtractor().extract(source)

        self.assertEqual(candidates, [])

    def test_extracts_payroll_preview_without_jobs_word(self) -> None:
        source = ForecastExtractionSource(
            research_id=1,
            file_id="file-1",
            document_hash="hash-1",
            source="Goldman Sachs",
            source_date="2026-02-10",
            document_name="nfp_preview.pdf",
            document_link=None,
            chunk_order=1,
            assertion_order=1,
            assertion_text="January payrolls below consensus: We estimate nonfarm payrolls rose by 45k in January, below consensus of +70k.",
            summary_text="January payrolls below consensus",
            evidence_text="We estimate nonfarm payrolls rose by 45k in January, below consensus of +70k and the two-month average of +53k.",
            qualifier_text=None,
            extraction_confidence="medium",
            created_run_id=12,
        )

        candidates = ForecastExtractor().extract(source)

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate.indicator_key, "us_nfp")
        self.assertEqual(candidate.period_text, "January 2026")
        self.assertEqual(candidate.forecast_value_numeric, 45000.0)
        self.assertEqual(candidate.forecast_unit, "jobs")
        self.assertEqual(candidate.review_status, "pending")

    def test_extracts_cpi_preview_without_explicit_mom_token(self) -> None:
        source = ForecastExtractionSource(
            research_id=1,
            file_id="file-1",
            document_hash="hash-1",
            source="Goldman Sachs",
            source_date="2026-03-10",
            document_name="cpi_preview.pdf",
            document_link=None,
            chunk_order=1,
            assertion_order=1,
            assertion_text="February CPI Forecast: We expect a 0.17% increase in February core CPI, corresponding to a year-over-year rate of 2.42%.",
            summary_text="February CPI Forecast",
            evidence_text="We expect a 0.17% increase in February core CPI (vs. +0.2% consensus), corresponding to a year-over-year rate of 2.42%.",
            qualifier_text=None,
            extraction_confidence="medium",
            created_run_id=12,
        )

        candidates = ForecastExtractor().extract(source)

        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate.indicator_key, "us_cpi_core_mom")
        self.assertEqual(candidate.period_text, "February 2026")
        self.assertEqual(candidate.forecast_value_numeric, 0.17)
        self.assertEqual(candidate.forecast_unit, "%")

    def test_store_sources_and_candidates_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            settings = make_settings(Path(tmpdir) / "analysis.db")
            store = AnalysisStore(settings.analysis_db_path)
            run = store.create_run("debug", "test", settings)
            document = HydratedParsedDocument(
                document=ParsedDocument(
                    id=5169,
                    document_name="goldman_nfp_preview.pdf",
                    source="Goldman Sachs",
                    source_date="2026-03-30",
                    parsed_data={"metadata": {"document_id": "file-1"}},
                    document_link="https://example.com/doc.pdf",
                    theme_count=1,
                    document_hash="hash-5169",
                ),
                themes=[],
                file_id="file-1",
            )
            chunks = [
                AnalysisChunkDraft(
                    chunk_order=1,
                    chunk_type="forecast_block",
                    title="NFP preview",
                    text="We forecast +57k jobs in NFP for April 3.",
                )
            ]
            evidence_units = [
                EvidenceUnitDraft(
                    chunk_order=1,
                    evidence_order=1,
                    evidence_type="theme_context",
                    text="We forecast +57k jobs in NFP for April 3.",
                )
            ]
            assertions = [
                AssertionDraft(
                    chunk_order=1,
                    assertion_order=1,
                    assertion_type="forecast",
                    text="Goldman Sachs forecasts +57k jobs in NFP for April 3.",
                    normalized_text="goldman sachs forecasts 57k jobs in nfp for april 3",
                    summary_text="NFP preview",
                    extraction_confidence="medium",
                    time_horizon="forward",
                )
            ]
            store.replace_document_analysis(
                run_id=run.id,
                parser_updated_at=datetime.fromisoformat("2026-03-30T00:00:00+00:00"),
                document=document,
                chunks=chunks,
                evidence_units=evidence_units,
                assertions=assertions,
            )
            store.set_document_analysis_version(
                research_id=document.research_id,
                analysis_version=settings.analysis_version,
                run_id=run.id,
            )

            sources = store.get_forecast_extraction_sources()
            self.assertEqual(len(sources), 1)

            candidates = ForecastExtractor().extract(sources[0])
            stored = store.upsert_forecast_candidates(candidates)

            self.assertEqual(stored, 1)
            counts = store.get_analysis_counts()
            self.assertEqual(counts["forecast_candidates"], 1)

            with store._connect() as conn:
                row = conn.execute(
                    """
                    SELECT indicator_key, forecast_value_numeric, release_date, review_status
                    FROM forecast_candidates
                    """
                ).fetchone()

        assert row is not None
        self.assertEqual(row["indicator_key"], "us_nfp")
        self.assertEqual(row["forecast_value_numeric"], 57000.0)
        self.assertEqual(row["release_date"], "2026-04-03")
        self.assertEqual(row["review_status"], "approved")

    def test_ignores_unrelated_chunk_evidence_and_probability_transitions(self) -> None:
        # Regression from live MS rates note (rid=2121): assertion is a UST yield
        # table, while concatenated chunk evidence mentions core CPI, a scenario
        # probability drop "from 21% to 6%", and a past date "on December 10".
        source = ForecastExtractionSource(
            research_id=2121,
            file_id="file-2121",
            document_hash="hash-2121",
            source="Morgan Stanley",
            source_date="2026-12-12",
            document_name="ms_ust_yields.pdf",
            document_link=None,
            chunk_order=4,
            assertion_order=1,
            assertion_text="Exhibit 7: UST yields, base case minus market forwards by tenor, end-2027 and end-2028.",
            summary_text="Exhibit 7: UST yields",
            evidence_text=(
                "November core CPI rose 0.2%, in line with our economists' forecast. "
                "Our base case lowers that scenario's probability from 21% to 6%. "
                "Our 2s10s curve sits at 10bp against 15bp on December 10."
            ),
            qualifier_text="base case",
            extraction_confidence="high",
            created_run_id=30,
        )
        self.assertEqual(ForecastExtractor().extract(source), [])

    def test_rejects_past_reference_date_and_inverted_probability_range_on_cpi_assertion(self) -> None:
        source = ForecastExtractionSource(
            research_id=2121,
            file_id="file-2121",
            document_hash="hash-2121",
            source="Morgan Stanley",
            source_date="2026-12-12",
            document_name="ms_cpi.pdf",
            document_link=None,
            chunk_order=4,
            assertion_order=2,
            assertion_text=(
                "For December core CPI, our base case lowers the upside-tail probability "
                "from 21% to 6% as of markets on December 10; we expect 0.20% to 0.25% m/m."
            ),
            summary_text="December core CPI outlook",
            evidence_text="",
            qualifier_text=None,
            extraction_confidence="high",
            created_run_id=30,
        )
        candidates = ForecastExtractor().extract(source)
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertEqual(c.indicator_key, "us_cpi_core_mom")
        self.assertIsNone(c.release_date)  # "on December 10" in a Dec 12 note is past, NOT 2027-12-10
        self.assertEqual(c.period_text, "December 2026")
        self.assertEqual(c.forecast_type, "range")
        self.assertEqual(c.forecast_value_low, 0.20)
        self.assertEqual(c.forecast_value_high, 0.25)

    def test_rolls_january_release_date_forward_from_december_source_date(self) -> None:
        source = ForecastExtractionSource(
            research_id=2199,
            file_id="file-2199",
            document_hash="hash-2199",
            source="Goldman Sachs",
            source_date="2026-12-20",
            document_name="jan_nfp.pdf",
            document_link=None,
            chunk_order=1,
            assertion_order=1,
            assertion_text="We forecast +140k jobs in NFP for January 8.",
            summary_text="January NFP preview",
            evidence_text="",
            qualifier_text=None,
            extraction_confidence="high",
            created_run_id=31,
        )
        candidates = ForecastExtractor().extract(source)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].release_date, "2027-01-08")


if __name__ == "__main__":
    unittest.main()
