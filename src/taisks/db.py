"""Database connection and migrations.

Migrations are plain SQL files in `migrations/`, applied in name order, each once.
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

DEFAULT_DSN = "postgresql://taisks:taisks@localhost:54330/taisks"


def _migrations() -> Path:
    """The image copies migrations/ next to the code; a checkout has it at the root."""
    override = os.environ.get("TAISKS_MIGRATIONS")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "migrations"


def dsn() -> str:
    return os.environ.get("TAISKS_DSN", DEFAULT_DSN)


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or dsn(), row_factory=dict_row)


def pool(url: str | None = None, max_size: int = 5) -> ConnectionPool:
    return ConnectionPool(
        url or dsn(), min_size=1, max_size=max_size, kwargs={"row_factory": dict_row}, open=False
    )


def migrate(conn: psycopg.Connection, folder: Path | None = None) -> list[str]:
    """Apply migrations not yet recorded. Returns the names applied."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migration "
        "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    done = {row["name"] for row in conn.execute("SELECT name FROM schema_migration")}
    applied = []
    for path in sorted((folder or _migrations()).glob("*.sql")):
        if path.name in done:
            continue
        conn.execute(path.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migration (name) VALUES (%s)", (path.name,))
        applied.append(path.name)
    conn.commit()
    return applied


if __name__ == "__main__":
    with connect() as c:
        print("applied:", migrate(c) or "nothing new")
