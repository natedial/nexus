"""PostgreSQL-backed corpus retrieval adapter over research_retrieval_chunks."""

from __future__ import annotations

from datetime import date, datetime
import logging
from typing import Any

import psycopg
from psycopg.rows import dict_row

from research_analysis_layer.services.tools.as_of import (
    AsOfScope,
    as_of_aware,
    bounded_search,
)

logger = logging.getLogger(__name__)

_MAX_SEARCH_RESULTS = 8
_MAX_EXCERPT_CHARS = 400
_MAX_CORPUS_SOURCES = 50


def _iso_date(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresRetrievalAdapter:
    """Query parser-owned ``research_retrieval_chunks`` in consolidated PostgreSQL.

    Provides ``research_search`` and ``research_corpus_info`` with native
    PostgreSQL full-text search (``websearch_to_tsquery`` + ``ts_rank_cd``)
    and an escaped ``ILIKE`` fallback for exact ticker/curve tokens when FTS
    returns zero hits.
    """

    def __init__(
        self,
        database_url: str,
        *,
        timeout_seconds: int = 30,
    ) -> None:
        self._database_url = database_url
        self._timeout = timeout_seconds

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._database_url,
            row_factory=dict_row,
            connect_timeout=self._timeout,
        )

    def search(
        self,
        query: str,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = _MAX_SEARCH_RESULTS,
        require_dated: bool = False,
        exclude_research_id: int | None = None,
    ) -> list[dict[str, Any]]:
        cleaned = " ".join(str(query or "").split())
        if not cleaned:
            return []

        capped_limit = max(1, min(int(limit or _MAX_SEARCH_RESULTS), _MAX_SEARCH_RESULTS))
        filters, filter_params = self._build_filters(
            date_from=date_from,
            date_to=date_to,
            require_dated=require_dated,
            exclude_research_id=exclude_research_id,
        )
        where_extra = (" AND " + " AND ".join(filters)) if filters else ""

        fts_sql = f"""
            WITH q AS (SELECT websearch_to_tsquery('english', %s) AS tsq)
            SELECT
                c.chunk_key AS chunk_id,
                c.research_id,
                c.title,
                c.text,
                c.page_start AS page_number,
                p.source,
                p.publisher,
                p.document_name,
                p.document_title,
                p.document_id,
                p.source_date,
                ts_rank_cd(
                    to_tsvector('english', coalesce(c.title, '') || ' ' || c.text),
                    q.tsq
                ) AS lexical_score
            FROM research_retrieval_chunks c
            JOIN parsed_research p ON p.id = c.research_id
            CROSS JOIN q
            WHERE q.tsq <> ''::tsquery
              AND to_tsvector('english', coalesce(c.title, '') || ' ' || c.text) @@ q.tsq
              {where_extra}
            ORDER BY lexical_score DESC, p.source_date DESC NULLS LAST, c.id DESC
            LIMIT %s
        """

        with self._connect() as conn:
            rows = conn.execute(
                fts_sql,
                (cleaned, *filter_params, capped_limit),
            ).fetchall()

            if not rows and len(cleaned) >= 2:
                like_pattern = f"%{_escape_like(cleaned)}%"
                fallback_where = " AND ".join(
                    [
                        "(c.text ILIKE %s ESCAPE '\\' OR coalesce(c.title, '') ILIKE %s ESCAPE '\\')",
                        *filters,
                    ]
                )
                fallback_sql = f"""
                    SELECT
                        c.chunk_key AS chunk_id,
                        c.research_id,
                        c.title,
                        c.text,
                        c.page_start AS page_number,
                        p.source,
                        p.publisher,
                        p.document_name,
                        p.document_title,
                        p.document_id,
                        p.source_date,
                        0.1::double precision AS lexical_score
                    FROM research_retrieval_chunks c
                    JOIN parsed_research p ON p.id = c.research_id
                    WHERE {fallback_where}
                    ORDER BY p.source_date DESC NULLS LAST, c.id DESC
                    LIMIT %s
                """
                rows = conn.execute(
                    fallback_sql,
                    (like_pattern, like_pattern, *filter_params, capped_limit),
                ).fetchall()

        return [self._normalize_row(dict(row)) for row in rows]

    def corpus_info(
        self,
        *,
        date_to: str | None = None,
        require_dated: bool = False,
        exclude_research_id: int | None = None,
    ) -> dict[str, Any]:
        filters, filter_params = self._build_filters(
            date_from=None,
            date_to=date_to,
            require_dated=require_dated,
            exclude_research_id=exclude_research_id,
        )
        where_clause = ("WHERE " + " AND ".join(filters)) if filters else ""

        summary_sql = f"""
            SELECT
                count(*) AS total_chunks,
                count(DISTINCT c.research_id) AS total_documents,
                min(p.source_date) AS min_date,
                max(p.source_date) AS max_date
            FROM research_retrieval_chunks c
            JOIN parsed_research p ON p.id = c.research_id
            {where_clause}
        """
        sources_sql = f"""
            SELECT
                coalesce(NULLIF(trim(p.publisher), ''), NULLIF(trim(p.source), ''), 'Unknown') AS source_name,
                count(*) AS chunk_count
            FROM research_retrieval_chunks c
            JOIN parsed_research p ON p.id = c.research_id
            {where_clause}
            GROUP BY 1
            ORDER BY chunk_count DESC, source_name ASC
            LIMIT %s
        """

        with self._connect() as conn:
            summary = dict(conn.execute(summary_sql, tuple(filter_params)).fetchone() or {})
            source_rows = conn.execute(
                sources_sql,
                (*filter_params, _MAX_CORPUS_SOURCES),
            ).fetchall()

        return {
            "backend": "postgres",
            "total_chunks": int(summary.get("total_chunks") or 0),
            "total_documents": int(summary.get("total_documents") or 0),
            "date_range": {
                "min": _iso_date(summary.get("min_date")),
                "max": _iso_date(summary.get("max_date")),
            },
            "sources": [
                {
                    "name": row["source_name"],
                    "chunk_count": int(row["chunk_count"]),
                }
                for row in source_rows
            ],
        }

    @staticmethod
    def _build_filters(
        *,
        date_from: str | None,
        date_to: str | None,
        require_dated: bool,
        exclude_research_id: int | None,
    ) -> tuple[list[str], list[Any]]:
        filters: list[str] = []
        params: list[Any] = []
        if require_dated:
            filters.append("p.source_date IS NOT NULL")
        if date_from:
            filters.append("p.source_date >= %s")
            params.append(date_from)
        if date_to:
            filters.append("p.source_date <= %s")
            params.append(date_to)
        if exclude_research_id is not None:
            filters.append("c.research_id <> %s")
            params.append(int(exclude_research_id))
        return filters, params

    @staticmethod
    def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
        lexical = float(row.get("lexical_score") or 0.0)
        source_path = (
            row.get("document_name")
            or row.get("document_title")
            or row.get("document_id")
            or ""
        )
        source_name = row.get("publisher") or row.get("source") or ""
        return {
            "chunk_id": row.get("chunk_id"),
            "research_id": (
                int(row["research_id"]) if row.get("research_id") is not None else None
            ),
            "source": source_name,
            "source_path": source_path,
            "source_date": _iso_date(row.get("source_date")),
            "title": row.get("title"),
            "page_number": row.get("page_number"),
            "text": row.get("text") or "",
            "hybrid_score": lexical,
            "lexical_score": lexical,
            "semantic_score": None,
        }


def create_postgres_retrieval_handlers(
    adapter: PostgresRetrievalAdapter,
) -> dict[str, Any]:
    """Create as-of-aware tool handlers for PostgreSQL corpus retrieval."""

    @as_of_aware
    def handle_search(
        input_data: dict[str, Any], as_of: AsOfScope | None = None
    ) -> Any:
        date_to = input_data.get("date_to")
        effective_date_to = as_of.clamp(date_to) if as_of else date_to
        exclude_id = as_of.exclude_research_id if as_of else None
        results = adapter.search(
            input_data.get("query", ""),
            date_from=input_data.get("date_from"),
            date_to=effective_date_to,
            limit=input_data.get("limit", _MAX_SEARCH_RESULTS),
            require_dated=as_of is not None,
            exclude_research_id=exclude_id,
        )
        if as_of is not None:
            filtered: list[dict[str, Any]] = []
            for item in results:
                if (
                    exclude_id is not None
                    and isinstance(item, dict)
                    and item.get("research_id") == exclude_id
                ):
                    continue
                filtered.append(item)
            self_withheld = len(results) - len(filtered)
            bounded = bounded_search(filtered, as_of)
            assert isinstance(bounded, dict)
            return {
                **bounded,
                "results": _sanitize_search_results(bounded["results"]),
                "withheld_count": int(bounded["withheld_count"]) + self_withheld,
            }
        return _sanitize_search_results(results)

    @as_of_aware
    def handle_corpus_info(
        input_data: dict[str, Any], as_of: AsOfScope | None = None
    ) -> dict[str, Any]:
        del input_data
        if as_of is not None:
            info = adapter.corpus_info(
                date_to=as_of.as_of.isoformat() if as_of.as_of else None,
                require_dated=True,
                exclude_research_id=as_of.exclude_research_id,
            )
            return {
                **info,
                "as_of": as_of.as_of.isoformat() if as_of.as_of else None,
            }
        return adapter.corpus_info()

    return {
        "research_search": handle_search,
        "research_corpus_info": handle_corpus_info,
    }


def _sanitize_search_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce search results to a bounded, untrusted evidence payload."""
    sanitized: list[dict[str, Any]] = []
    for item in results[:_MAX_SEARCH_RESULTS]:
        if not isinstance(item, dict):
            continue
        sanitized.append(
            {
                "chunk_id": item.get("chunk_id"),
                "research_id": item.get("research_id"),
                "source": item.get("source"),
                "source_path": item.get("source_path"),
                "source_date": item.get("source_date"),
                "title": item.get("title"),
                "page_number": item.get("page_number"),
                "text_excerpt": _truncate_excerpt(item.get("text")),
                "hybrid_score": item.get("hybrid_score"),
                "lexical_score": item.get("lexical_score"),
                "semantic_score": item.get("semantic_score"),
            }
        )
    return sanitized


def _truncate_excerpt(value: Any) -> str:
    """Bound untrusted corpus text before returning it to the model."""
    if value is None:
        return ""
    text = " ".join(str(value).split())
    if len(text) > _MAX_EXCERPT_CHARS:
        text = text[:_MAX_EXCERPT_CHARS].rstrip() + "..."
    return text
