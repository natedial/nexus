"""Container healthcheck supporting both PostgreSQL and SQLite analysis stores."""

from __future__ import annotations

import sqlite3
import sys

import psycopg

from research_analysis_layer.config import Settings


def check_health(settings: Settings | None = None, *, timeout_seconds: int = 5) -> bool:
    """Return True when the configured analysis database answers SELECT 1."""
    cfg = settings or Settings.from_env()
    url = cfg.analysis_db_url
    if cfg.uses_postgres or url.startswith("postgres://"):
        with psycopg.connect(url, connect_timeout=timeout_seconds) as conn:
            conn.execute("SELECT 1").fetchone()
        return True

    db_path = cfg.analysis_db_path
    if not db_path.exists():
        return False
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return True


def main() -> int:
    try:
        return 0 if check_health() else 1
    except Exception as exc:
        print(f"healthcheck failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
