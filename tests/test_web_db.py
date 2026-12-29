"""Dashboard routes and live configuration, against a real PostgreSQL."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import httpx

from bargain_hunter import profiles
from bargain_hunter.engine import Engine
from bargain_hunter.evaluators.base import SearchSpec
from bargain_hunter.notify import Notifier
from bargain_hunter.sources.fixture import FixtureSource
from bargain_hunter.web.app import create_app
from bargain_hunter.worker import Worker

from test_pipeline_db import GOOD, LIQUID, UNTESTED


@asynccontextmanager
async def client(pool):
    app = create_app(pool, run_migrations=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def seed(pool, conn, tmp_path):
    await profiles.ensure_defaults(conn)
    f = tmp_path / "items.json"
    f.write_text(json.dumps([GOOD, LIQUID, UNTESTED]))
    cur = await conn.execute("SELECT * FROM saved_searches ORDER BY id LIMIT 1")
    spec = SearchSpec.from_row(await cur.fetchone())
    await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, (await _settings(conn)), detail_budget=6)
    return spec


async def _settings(conn):
    from bargain_hunter.settings import Settings
    return await Settings(ttl_s=0).load(conn)


async def test_every_page_renders(pool, conn, tmp_path):
    await seed(pool, conn, tmp_path)
    cur = await conn.execute("SELECT id FROM listings ORDER BY id")
    ids = [r["id"] for r in await cur.fetchall()]
    async with client(pool) as c:
        for path in ["/", "/?show=rejected", "/?tier=strong", "/searches", "/searches/new", "/searches/new?evaluator=generic",
                     "/searches/1", "/watchlist", "/performance", "/settings", "/catalog", "/catalog?q=845&min_cores=8",
                     *[f"/listings/{i}" for i in ids]]:
            r = await c.get(path)
            assert r.status_code == 200, (path, r.text[:500])
        feed = (await c.get("/")).text
        assert "HP EliteBook 845 G8" in feed and "$62.00" in feed
        rejected = (await c.get("/?show=rejected")).text
        assert "liquid" in rejected.lower()
        detail = (await c.get(f"/listings/{ids[0]}")).text
        assert "verified" in detail and "Recommended max" in detail and "Score breakdown" in detail
        health = (await c.get("/healthz")).json()
        assert health["ok"] and health["db"]
        metrics = (await c.get("/metrics")).text
        assert "bargain_hunter_searches_enabled 3.0" in metrics


async def test_search_crud_through_forms(pool, conn):
    await profiles.ensure_defaults(conn)
    async with client(pool) as c:
        form = {"name": "Test search", "keywords": "(5850u, 5650u)", "evaluator": "hardware", "enabled": "on",
                "max_delivered_price": "80", "listing_types": ["FIXED_PRICE", "AUCTION"], "poll_interval_s": "120",
                "priority": "1", "req.min_cores": "8", "req.min_max_ram_gb": "64", "req.ssd": "any",
                "req.accepted_defects": ["broken_screen", "missing_ssd"], "req.excluded_defects": ["liquid_damage"],
                "req.unknown_condition": "reject", "notify_min_tier": "exceptional"}
        r = await c.post("/searches/save", data=form)
        assert r.status_code == 303
        cur = await conn.execute("SELECT * FROM saved_searches WHERE name='Test search'")
        s = await cur.fetchone()
        assert s["enabled"] and s["max_delivered_price"] == 80 and s["poll_interval_s"] == 120
        assert s["listing_types"] == ["FIXED_PRICE", "AUCTION"]
        req = s["requirements"]
        assert req["min_cores"] == 8 and req["unknown_condition"] == "reject"
        assert req["accepted_defects"] == ["broken_screen", "missing_ssd"] and req["allow_bare_board"] is False

        # edit via raw JSON
        r = await c.post("/searches/save", data={**form, "id": str(s["id"]), "use_json": "on",
                                                 "requirements_json": json.dumps({**req, "min_cores": 12})})
        cur = await conn.execute("SELECT requirements FROM saved_searches WHERE id=%s", (s["id"],))
        assert (await cur.fetchone())["requirements"]["min_cores"] == 12

        await c.post(f"/searches/{s['id']}/toggle")
        cur = await conn.execute("SELECT enabled FROM saved_searches WHERE id=%s", (s["id"],))
        assert (await cur.fetchone())["enabled"] is False

        r = await c.post(f"/searches/{s['id']}/clone")
        assert r.status_code == 303
        cur = await conn.execute("SELECT count(*) AS n FROM saved_searches WHERE name LIKE 'Test search (copy%%'")
        assert (await cur.fetchone())["n"] == 1

        await c.post(f"/searches/{s['id']}/delete")
        cur = await conn.execute("SELECT count(*) AS n FROM saved_searches WHERE id=%s", (s["id"],))
        assert (await cur.fetchone())["n"] == 0

        bad = await c.post("/searches/save", data={**form, "keywords": "x" * 101})
        assert bad.status_code == 400
        bad = await c.post("/searches/save", data={**form, "poll_interval_s": "10"})
        assert bad.status_code == 400


async def test_settings_and_watchlist_and_outcome(pool, conn, tmp_path):
    await seed(pool, conn, tmp_path)
    async with client(pool) as c:
        r = await c.post("/settings/scoring", data={"value": json.dumps({"tiers": {"strong": 70}})})
        assert r.status_code == 303 and "saved=scoring" in r.headers["location"]
        s = await _settings(conn)
        assert s["scoring"]["tiers"]["strong"] == 70 and s["scoring"]["tiers"]["exceptional"] == 80  # merged
        r = await c.post("/settings/scoring", data={"value": "not json"})
        assert "error=" in r.headers["location"]
        await c.post("/settings/scoring/reset")
        assert (await _settings(conn))["scoring"]["tiers"]["strong"] == 62

        await c.post("/listings/1/watch", data={"on": "1", "note": "check hinge", "target_price": "45"})
        assert "check hinge" in (await c.get("/watchlist")).text
        await c.post("/listings/1/outcome", data={"decision": "purchased", "purchase_price": "62", "booted": "yes",
                                                  "actual_ram_gb": "32"})
        cur = await conn.execute("SELECT * FROM outcomes WHERE listing_id=1")
        o = await cur.fetchone()
        assert o["booted"] is True and o["actual_ram_gb"] == 32
        await c.post("/listings/1/feedback", data={"search_id": "1", "value": "false_positive"})
        assert "1" in (await c.get("/performance")).text


async def test_ui_change_wakes_worker_without_restart(pool, conn, tmp_path):
    await profiles.ensure_defaults(conn)
    f = tmp_path / "items.json"
    f.write_text("[]")
    w = Worker(pool, {"ebay": FixtureSource(f)})
    listener = asyncio.create_task(w.listen_loop())
    try:
        await asyncio.sleep(0.5)
        w.wake.clear()
        async with client(pool) as c:
            await c.post("/searches/2/toggle")
        await asyncio.wait_for(w.wake.wait(), timeout=3)
    finally:
        listener.cancel()
    # and the poller honours the change: the disabled search is no longer due
    await conn.execute("UPDATE saved_searches SET next_run_at = now() - interval '1 minute'")
    polled = await w.poll_once()
    assert polled == 2
    cur = await conn.execute("SELECT id, last_run_at IS NOT NULL AS ran FROM saved_searches ORDER BY id")
    assert [r["ran"] for r in await cur.fetchall()] == [True, False, True]
