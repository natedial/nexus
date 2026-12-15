"""Tests for canonical PostgreSQL corpus retrieval over research_retrieval_chunks."""

from __future__ import annotations

from datetime import date
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from research_analysis_layer.main import _retrieval_report, register_agent_tools
from research_analysis_layer.services.tools.as_of import AsOfScope, parse_day
from research_analysis_layer.services.tools.postgres_retrieval_adapter import (
    PostgresRetrievalAdapter,
    create_postgres_retrieval_handlers,
)
from research_analysis_layer.services.tools.registry import ToolRegistry


class _FakeCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self._responses = list(responses)
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
        self.executed.append((sql, tuple(params)))
        rows = self._responses.pop(0) if self._responses else []
        return _FakeCursor(rows)


def _chunk_row(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "chunk_id": "chk-1",
        "research_id": 10,
        "title": "US Rates",
        "text": "Core CPI slowed in August while 2s10s steepened.",
        "page_number": 2,
        "source": "Goldman Sachs",
        "publisher": "Goldman Sachs",
        "document_name": "gs_rates_20260915.pdf",
        "document_title": "US Rates Outlook",
        "document_id": "drive-10",
        "source_date": date(2026, 9, 15),
        "lexical_score": 0.42,
    }
    base.update(overrides)
    return base


def test_search_runs_fts_query_with_filters_and_normalizes_dates() -> None:
    conn = _FakeConn([[_chunk_row()]])
    adapter = PostgresRetrievalAdapter("postgresql://nexus:nexus@localhost:5432/nexus")

    with patch.object(adapter, "_connect", return_value=conn):
        hits = adapter.search(
            "core CPI",
            date_from="2026-09-01",
            date_to="2026-09-20",
            limit=5,
            require_dated=True,
            exclude_research_id=7,
        )

    assert len(hits) == 1
    assert hits[0]["chunk_id"] == "chk-1"
    assert hits[0]["research_id"] == 10
    assert hits[0]["source"] == "Goldman Sachs"
    assert hits[0]["source_path"] == "gs_rates_20260915.pdf"
    assert hits[0]["source_date"] == "2026-09-15"
    assert hits[0]["lexical_score"] == pytest.approx(0.42)
    assert hits[0]["hybrid_score"] == pytest.approx(0.42)
    assert hits[0]["semantic_score"] is None

    assert len(conn.executed) == 1
    sql, params = conn.executed[0]
    assert "websearch_to_tsquery('english', %s)" in sql
    assert "p.source_date IS NOT NULL" in sql
    assert "p.source_date >= %s" in sql
    assert "p.source_date <= %s" in sql
    assert "c.research_id <> %s" in sql
    assert params == ("core CPI", "2026-09-01", "2026-09-20", 7, 5)


def test_search_falls_back_to_escaped_ilike_when_fts_returns_empty() -> None:
    conn = _FakeConn([[], [_chunk_row(chunk_id="chk-2", text="RX-UB 50% move")]])
    adapter = PostgresRetrievalAdapter("postgresql://nexus:nexus@localhost:5432/nexus")

    with patch.object(adapter, "_connect", return_value=conn):
        hits = adapter.search("RX-UB 50%", limit=3)

    assert len(hits) == 1
    assert hits[0]["chunk_id"] == "chk-2"
    assert len(conn.executed) == 2
    fallback_sql, fallback_params = conn.executed[1]
    assert "ILIKE %s ESCAPE" in fallback_sql
    assert fallback_params[0] == "%RX-UB 50\\%%"
    assert fallback_params[1] == "%RX-UB 50\\%%"
    assert fallback_params[2] == 3


def test_search_blank_query_short_circuits_without_connecting() -> None:
    adapter = PostgresRetrievalAdapter("postgresql://nexus:nexus@localhost:5432/nexus")
    with patch.object(adapter, "_connect") as mock_connect:
        assert adapter.search("   ") == []
    mock_connect.assert_not_called()


def test_corpus_info_returns_summary_and_sources() -> None:
    conn = _FakeConn(
        [
            [
                {
                    "total_chunks": 21385,
                    "total_documents": 1910,
                    "min_date": date(2025, 2, 5),
                    "max_date": date(2026, 12, 12),
                }
            ],
            [
                {"source_name": "Goldman Sachs", "chunk_count": 4200},
                {"source_name": "Morgan Stanley", "chunk_count": 3100},
            ],
        ]
    )
    adapter = PostgresRetrievalAdapter("postgresql://nexus:nexus@localhost:5432/nexus")

    with patch.object(adapter, "_connect", return_value=conn):
        info = adapter.corpus_info(date_to="2026-09-20", require_dated=True, exclude_research_id=3)

    assert info["backend"] == "postgres"
    assert info["total_chunks"] == 21385
    assert info["total_documents"] == 1910
    assert info["date_range"] == {"min": "2025-02-05", "max": "2026-12-12"}
    assert info["sources"][0] == {"name": "Goldman Sachs", "chunk_count": 4200}
    assert "p.source_date IS NOT NULL" in conn.executed[0][0]
    assert "p.source_date <= %s" in conn.executed[0][0]
    assert "c.research_id <> %s" in conn.executed[0][0]


def test_handlers_enforce_as_of_date_and_exclude_self_document() -> None:
    scope = AsOfScope(as_of=parse_day("2026-09-20"), exclude_research_id=3)
    calls: list[dict[str, Any]] = []

    class StubAdapter:
        def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
            calls.append({"query": query, **kwargs})
            return [
                {"chunk_id": "ok", "research_id": 1, "source_date": "2026-09-19", "text": "x" * 500},
                {"chunk_id": "self", "research_id": 3, "source_date": "2026-09-20", "text": "self"},
                {"chunk_id": "future", "research_id": 2, "source_date": "2026-09-25", "text": "late"},
                {"chunk_id": "undated", "research_id": 4, "source_date": None, "text": "none"},
            ]

        def corpus_info(self, **kwargs: Any) -> dict[str, Any]:
            calls.append({"corpus_info": kwargs})
            return {
                "backend": "postgres",
                "total_chunks": 100,
                "total_documents": 10,
                "date_range": {"min": "2026-01-01", "max": "2026-09-20"},
                "sources": [],
            }

    registry = ToolRegistry()
    for name, handler in create_postgres_retrieval_handlers(StubAdapter()).items():  # type: ignore[arg-type]
        registry.register_handler(name, handler)

    with registry.as_of_scope(scope):
        res = registry.invoke("research_search", {"query": "CPI", "date_to": "2026-12-31"})
        info = registry.invoke("research_corpus_info", {})

    assert res["is_error"] is False
    assert calls[0]["date_to"] == "2026-09-20"
    assert calls[0]["require_dated"] is True
    assert calls[0]["exclude_research_id"] == 3
    assert [item["chunk_id"] for item in res["content"]["results"]] == ["ok"]
    assert res["content"]["withheld_count"] == 3
    assert len(res["content"]["results"][0]["text_excerpt"]) == 403  # 400 + "..."

    assert info["is_error"] is False
    assert info["content"]["as_of"] == "2026-09-20"
    assert calls[1]["corpus_info"] == {
        "date_to": "2026-09-20",
        "require_dated": True,
        "exclude_research_id": 3,
    }


def test_unknown_as_of_date_refuses_postgres_retrieval_tools() -> None:
    adapter = PostgresRetrievalAdapter("postgresql://nexus:nexus@localhost:5432/nexus")
    registry = ToolRegistry()
    for name, handler in create_postgres_retrieval_handlers(adapter).items():
        registry.register_handler(name, handler)

    with registry.as_of_scope(AsOfScope(as_of=None)):
        res = registry.invoke("research_search", {"query": "CPI"})
        info = registry.invoke("research_corpus_info", {})

    assert res["is_error"] is True
    assert "as-of" in res["content"]
    assert info["is_error"] is True
    assert "as-of" in info["content"]


def test_register_agent_tools_wires_postgres_retrieval_when_parsed_db_url_set() -> None:
    store = MagicMock()
    settings = MagicMock()
    settings.tholos_enabled = False
    settings.parsed_database_url = "postgresql://nexus:nexus@localhost:5432/nexus"
    settings.request_timeout_seconds = 15
    settings.consensus_min_publishers = 2

    registry = ToolRegistry()
    with patch(
        "research_analysis_layer.services.tools.postgres_retrieval_adapter.PostgresRetrievalAdapter.search",
        return_value=[{"chunk_id": "pg-1", "research_id": 2, "source_date": "2026-09-15", "text": "hit"}],
    ):
        register_agent_tools(registry, settings, store)
        result = registry.invoke("research_search", {"query": "CPI"})

    assert result["is_error"] is False
    assert result["content"][0]["chunk_id"] == "pg-1"


def test_retrieval_report_summarizes_postgres_corpus() -> None:
    settings = MagicMock()
    settings.tholos_enabled = False
    settings.analyst_tools_enabled = True
    settings.parsed_database_url = "postgresql://nexus:nexus@localhost:5432/nexus"
    settings.request_timeout_seconds = 15

    with patch(
        "research_analysis_layer.main.PostgresRetrievalAdapter.corpus_info",
        return_value={
            "backend": "postgres",
            "total_chunks": 21385,
            "total_documents": 1910,
            "date_range": {"min": "2025-02-05", "max": "2026-12-12"},
            "sources": [],
        },
    ):
        report = _retrieval_report(settings)

    assert report == {
        "tools_enabled": True,
        "backend": "postgres",
        "total_chunks": 21385,
        "total_documents": 1910,
        "date_range": {"min": "2025-02-05", "max": "2026-12-12"},
    }
