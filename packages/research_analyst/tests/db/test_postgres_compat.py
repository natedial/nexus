"""Unit tests for PostgreSQL sqlite-compat SQL adaptation."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from psycopg.types.json import Jsonb

from research_analysis_layer.db.analysis_store import AnalysisStore
from research_analysis_layer.db.postgres_compat import (
    PostgresCompatConnection,
    returning_column_for_insert,
)
from research_analysis_layer.db.postgres_parsed_client import PostgresParsedDbClient


def test_returning_column_skips_analysis_documents():
    sql = """
        INSERT INTO analysis_documents (research_id, document_hash, ingested_at)
        VALUES (%s, %s, %s)
        ON CONFLICT(research_id) DO UPDATE SET document_hash = excluded.document_hash
    """
    assert returning_column_for_insert(sql) is None


def test_returning_column_defaults_to_id_for_serial_tables():
    sql = """
        INSERT INTO analysis_runs (
            run_type, status, trigger_source, analysis_version,
            chunker_version, assertion_extractor_version, resolver_version,
            started_at, notes
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    """
    assert returning_column_for_insert(sql) == "id"


def test_returning_column_includes_analysis_reviews_and_skips_non_id_tables():
    assert (
        returning_column_for_insert(
            "INSERT INTO analysis_reviews (review_scope, review_key, payload_json, created_at) "
            "VALUES (%s, %s, %s, %s)"
        )
        == "id"
    )
    for table in (
        "shadow_document_analysis",
        "consensus_cluster_state",
        "shadow_street_digest",
        "document_analysis",
        "debate_verdicts",
    ):
        assert (
            returning_column_for_insert(f"INSERT INTO {table} (col) VALUES (%s)") is None
        )


def test_execute_does_not_append_returning_id_for_analysis_documents():
    conn = MagicMock()
    executed_sql: list[str] = []

    def capture_execute(sql: str, params: tuple[object, ...] = ()) -> MagicMock:
        executed_sql.append(sql)
        return MagicMock(fetchone=MagicMock(return_value=None))

    conn.execute.side_effect = capture_execute
    wrapper = PostgresCompatConnection(conn)
    wrapper.execute(
        """
        INSERT INTO analysis_documents (
            research_id, document_hash, ingested_at
        ) VALUES (?, ?, ?)
        ON CONFLICT(research_id) DO UPDATE SET ingested_at = excluded.ingested_at
        """,
        (42, "hash", "2026-01-01T00:00:00+00:00"),
    )
    assert len(executed_sql) == 1
    assert "RETURNING" not in executed_sql[0].upper()


def test_execute_does_not_append_returning_id_for_composite_pk_tables():
    conn = MagicMock()
    executed_sql: list[str] = []

    def capture_execute(sql: str, params: tuple[object, ...] = ()) -> MagicMock:
        executed_sql.append(sql)
        return MagicMock(fetchone=MagicMock(return_value=None))

    conn.execute.side_effect = capture_execute
    wrapper = PostgresCompatConnection(conn)

    statements = [
        (
            "INSERT INTO shadow_document_analysis (research_id, document_hash, analysis_version, run_id, variant, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(research_id, document_hash, analysis_version, run_id, variant) DO UPDATE SET payload_json = excluded.payload_json",
            (1, "h", "argmap-v1", "1", "debate", "{}", "2026-01-01T00:00:00+00:00"),
        ),
        (
            "INSERT INTO consensus_cluster_state (cluster_key, subject, predicate, horizon_bucket, sign, source_diversity, positions_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ck", "rates", "cuts", "12m", "pos", 2, "[]", "2026-01-01T00:00:00+00:00"),
        ),
        (
            "INSERT INTO shadow_street_digest (batch_key, generated_at, mode, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(batch_key, generated_at) DO UPDATE SET payload_json = excluded.payload_json",
            ("b1", "2026-01-01T00:00:00+00:00", "shadow", "{}", "2026-01-01T00:00:00+00:00"),
        ),
    ]
    for sql, params in statements:
        cursor = wrapper.execute(sql, params)
        assert cursor.lastrowid is None

    assert len(executed_sql) == 3
    for sql in executed_sql:
        assert "RETURNING" not in sql.upper()


def test_execute_appends_returning_id_for_analysis_runs():
    conn = MagicMock()
    executed_sql: list[str] = []

    def capture_execute(sql: str, params: tuple[object, ...] = ()) -> MagicMock:
        executed_sql.append(sql)
        return MagicMock(fetchone=MagicMock(return_value={"id": 7}))

    conn.execute.side_effect = capture_execute
    wrapper = PostgresCompatConnection(conn)
    cursor = wrapper.execute(
        "INSERT INTO analysis_runs (run_type, status) VALUES (?, ?)",
        ("batch", "running"),
    )
    assert executed_sql[0].rstrip().endswith("RETURNING id")
    assert cursor.lastrowid == 7


def test_get_forecast_extraction_sources_uses_string_agg_on_postgres():
    store = AnalysisStore(database_url="postgresql://nexus:nexus@localhost:5432/nexus")
    executed_sql: list[str] = []

    class FakeCursor:
        def fetchall(self):
            return []

    class FakeConn:
        def execute(self, sql, params=()):
            executed_sql.append(sql)
            return FakeCursor()

    @contextmanager
    def fake_connect():
        yield FakeConn()

    with patch.object(store, "_connect", fake_connect):
        sources = store.get_forecast_extraction_sources(limit=10)

    assert sources == []
    assert len(executed_sql) == 1
    assert "string_agg(e.text, ' ')" in executed_sql[0]
    assert "group_concat" not in executed_sql[0].lower()


def test_postgres_insert_economic_event_forecasts_uses_research_id_and_jsonb_payload():
    client = PostgresParsedDbClient("postgresql://nexus:nexus@localhost:5432/nexus")
    executed: list[tuple[str, tuple[object, ...]]] = []

    class FakeTx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def transaction(self):
            return FakeTx()

        def execute(self, sql, params):
            executed.append((sql, params))

    row = {
        "parsed_research_id": 42,
        "indicator_key": "us_cpi_core_mom",
        "forecast_value_numeric": 0.3,
        "economic_event_id": "99",
    }

    with patch.object(client, "_connect", return_value=FakeConn()):
        count = client.insert_economic_event_forecasts([row])

    assert count == 1
    assert len(executed) == 1
    sql, params = executed[0]
    assert "INSERT INTO economic_event_forecasts (research_id, payload)" in sql
    assert params[0] == 42
    assert isinstance(params[1], Jsonb)
    assert params[1].obj == row
