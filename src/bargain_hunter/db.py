"""PostgreSQL access: a shared async pool and a forward-only migration runner."""

from __future__ import annotations

import logging
import os
from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

# Wakes the worker when a search or setting changes, so edits apply at once.
CONFIG_CHANNEL = "bh_config_changed"
_MIGRATION_LOCK = 0x6268_6D69  # "bhmi"


def database_url() -> str:
    url = os.environ.get("BH_DATABASE_URL")
    if not url:
        raise RuntimeError("BH_DATABASE_URL is not set")
    return url


def make_pool(url: str | None = None, *, min_size: int = 1, max_size: int = 5) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        url or database_url(),
        min_size=min_size,
        max_size=max_size,
        kwargs={"row_factory": dict_row, "autocommit": True},
        open=False,
    )


def _migrations() -> list[tuple[str, str]]:
    files = resources.files("bargain_hunter").joinpath("migrations")
    out = [(f.name.split("_", 1)[0], f.read_text()) for f in files.iterdir() if f.name.endswith(".sql")]
    return sorted(out)


async def migrate(conn: AsyncConnection) -> list[str]:
    """Apply pending migrations, each in its own transaction, under an advisory
    lock so the web and worker processes can both call this at start-up."""
    applied: list[str] = []
    await conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK,))
    try:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        done = {r["version"] if isinstance(r, dict) else r[0] for r in await cur.fetchall()}
        for version, sql in _migrations():
            if version in done:
                continue
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            log.info("applied migration %s", version)
            applied.append(version)
    finally:
        await conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK,))
    return applied


async def notify_config_changed(conn: AsyncConnection, what: str = "") -> None:
    await conn.execute("SELECT pg_notify(%s, %s)", (CONFIG_CHANNEL, what))
