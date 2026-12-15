"""Tests for the PostgreSQL/SQLite container healthcheck."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

from research_analysis_layer.config import Settings
from research_analysis_layer.healthcheck import check_health


def _settings(db_url: str, tmp_path: Path) -> Settings:
    return Settings(
        analysis_db_url=db_url,
        parsed_db_url="",
        parsed_db_key="",
        parsed_database_url=db_url if db_url.startswith("postgres") else None,
        calendar_db_url="",
        calendar_db_key="",
        calendar_database_url=None,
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


def test_healthcheck_uses_psycopg_for_postgres_urls(tmp_path: Path) -> None:
    cfg = _settings("postgresql://nexus:nexus@localhost:5432/nexus", tmp_path)
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.execute.return_value.fetchone.return_value = (1,)

    with patch("research_analysis_layer.healthcheck.psycopg.connect", return_value=fake_conn) as mock_connect:
        assert check_health(cfg) is True

    mock_connect.assert_called_once_with(
        "postgresql://nexus:nexus@localhost:5432/nexus",
        connect_timeout=5,
    )
    fake_conn.execute.assert_called_once_with("SELECT 1")


def test_healthcheck_checks_sqlite_file_existence_and_query(tmp_path: Path) -> None:
    db_file = tmp_path / "analysis.db"
    cfg = _settings(f"sqlite:///{db_file}", tmp_path)

    assert check_health(cfg) is False

    conn = sqlite3.connect(db_file)
    conn.close()
    assert check_health(cfg) is True
