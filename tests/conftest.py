"""Database tests run against a disposable PostgreSQL named by
BH_TEST_DATABASE_URL (they are skipped without it). The schema is rebuilt once
per session and every table is truncated before each test."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

TEST_URL = os.environ.get("BH_TEST_DATABASE_URL")


@pytest.fixture(scope="session")
def db_url():
    if not TEST_URL:
        pytest.skip("BH_TEST_DATABASE_URL not set")
    os.environ["BH_DATABASE_URL"] = TEST_URL
    return TEST_URL


@pytest.fixture(scope="session")
async def pool(db_url):
    from bargain_hunter import db

    p = db.make_pool(db_url, max_size=8)
    await p.open()
    async with p.connection() as c:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await db.migrate(c)
    yield p
    await p.close()


@pytest.fixture
async def conn(pool):
    async with pool.connection() as c:
        cur = await c.execute(
            "SELECT string_agg(quote_ident(tablename), ', ') AS t FROM pg_tables"
            " WHERE schemaname = 'public' AND tablename <> 'schema_migrations'")
        tables = (await cur.fetchone())["t"]
        await c.execute(f"TRUNCATE {tables} RESTART IDENTITY CASCADE")
        yield c
