"""Tests run against a real Postgres: the compose database's server, in a
database of their own (taisks_test). Without it they are skipped."""

import os

import psycopg
import pytest
from psycopg.rows import dict_row

from taisks import db, store

ADMIN_DSN = os.environ.get("TAISKS_DSN", db.DEFAULT_DSN)
TEST_DSN = os.environ.get("TAISKS_TEST_DSN", ADMIN_DSN.rsplit("/", 1)[0] + "/taisks_test")


@pytest.fixture(scope="session")
def dsn() -> str:
    try:
        with psycopg.connect(ADMIN_DSN, autocommit=True, connect_timeout=2) as admin:
            name = TEST_DSN.rsplit("/", 1)[1]
            if not admin.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (name,)
            ).fetchone():
                admin.execute(f'CREATE DATABASE "{name}"')
    except psycopg.OperationalError:
        pytest.skip("no Postgres (docker compose up -d)")
    with psycopg.connect(TEST_DSN, row_factory=dict_row) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        db.migrate(conn)
    return TEST_DSN


@pytest.fixture
def conn(dsn):
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        c.execute(
            "TRUNCATE item, tag, item_tag, item_blocker, comment, session_read, tag_proposal, "
            "client, oauth_token, oauth_grant, oauth_client RESTART IDENTITY CASCADE"
        )
        for path, flat in [("email", True), ("research", False), ("research/lab", False),
                           ("research/lab/widget", False), ("homelab", False)]:  # fmt: skip
            store.add_tag(c, path, note=f"about {path}", flat=flat)
        c.execute("UPDATE tag SET doc = 'https://notion.example/repro' WHERE path = 'research/lab'")
        c.commit()
        yield c
        c.rollback()


@pytest.fixture
def duet() -> store.Actor:
    return store.Actor("duet", "s-duet")


@pytest.fixture
def code() -> store.Actor:
    return store.Actor("claude-code", "s-code")


# The running-server fixture lives with the end-to-end tests; other test files use it too.
from tests.test_app import server  # noqa: F401
