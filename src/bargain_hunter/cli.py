"""Entry point: ``bargain-hunter web|worker|migrate|health``."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys

from bargain_hunter import db, profiles


def make_sources() -> dict:
    """BH_SOURCE=fixture (with BH_FIXTURE_PATH) runs offline; otherwise eBay."""
    if os.environ.get("BH_SOURCE") == "fixture":
        from bargain_hunter.sources.fixture import FixtureSource

        return {"ebay": FixtureSource(os.environ["BH_FIXTURE_PATH"])}
    from bargain_hunter.sources.ebay import EbayBrowse

    return {"ebay": EbayBrowse()}


async def _migrate() -> None:
    pool = db.make_pool()
    await pool.open()
    try:
        async with pool.connection() as conn:
            await db.migrate(conn)
            await profiles.ensure_defaults(conn)
    finally:
        await pool.close()


async def _worker() -> None:
    from bargain_hunter.worker import Worker

    pool = db.make_pool(max_size=6)
    await pool.open()
    try:
        async with pool.connection() as conn:
            await db.migrate(conn)
            await profiles.ensure_defaults(conn)
        sources = make_sources()
        await Worker(pool, sources).run()
        for s in sources.values():
            await s.aclose()
    finally:
        await pool.close()


async def _health(name: str, max_age: float) -> int:
    import psycopg

    async with await psycopg.AsyncConnection.connect(db.database_url()) as conn:
        cur = await conn.execute("SELECT extract(epoch FROM now() - at) FROM heartbeats WHERE name = %s", (name,))
        row = await cur.fetchone()
    if not row or float(row[0]) > max_age:
        print(f"{name} heartbeat {'missing' if not row else f'{float(row[0]):.0f}s old'}", file=sys.stderr)
        return 1
    print(f"{name} ok ({float(row[0]):.0f}s)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bargain-hunter")
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("web", help="dashboard")
    w.add_argument("--host", default=os.environ.get("BH_HOST", "127.0.0.1"))
    w.add_argument("--port", type=int, default=int(os.environ.get("BH_PORT", "8760")))
    sub.add_parser("worker", help="poller, notifier and background jobs")
    sub.add_parser("migrate", help="apply migrations and seed the default searches")
    h = sub.add_parser("health", help="exit 1 if a worker heartbeat is stale")
    h.add_argument("--name", default="poller")
    h.add_argument("--max-age", type=float, default=300)
    a = p.parse_args(argv)
    logging.basicConfig(level=os.environ.get("BH_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs at INFO; keep it quiet.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if a.cmd == "web":
        import uvicorn

        from bargain_hunter.web.app import create_app

        uvicorn.run(create_app(), host=a.host, port=a.port, proxy_headers=True, log_level="info")
        return 0
    if a.cmd == "worker":
        asyncio.run(_worker())
        return 0
    if a.cmd == "migrate":
        asyncio.run(_migrate())
        return 0
    return asyncio.run(_health(a.name, a.max_age))


if __name__ == "__main__":
    sys.exit(main())
