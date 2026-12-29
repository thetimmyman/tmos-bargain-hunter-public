"""The poll pipeline against a real PostgreSQL: dedupe, history, alerting."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
import respx
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from bargain_hunter import db, repo
from bargain_hunter.engine import Engine
from bargain_hunter.evaluators.base import SearchSpec
from bargain_hunter.notify import Message, Notifier, claim
from bargain_hunter.sources.fixture import FixtureSource
from bargain_hunter.web import ops

from helpers import hw_search, listing, settings

NTFY = "http://ntfy.test/bh-deals"
NTFY_ROOT = "http://ntfy.test/"


def item(n: int, title: str, price: str, ship: str | None = "10.00", *, desc: str = "", age: int = 5, **extra):
    s = {"itemId": f"v1|9000000{n:05d}|0", "title": title, "price": {"value": price, "currency": "USD"},
         "buyingOptions": ["FIXED_PRICE"], "condition": "For parts or not working", "conditionId": "7000",
         "itemWebUrl": f"https://example.invalid/itm/9000000{n:05d}", "categories": [{"categoryId": "177"}],
         "seller": {"username": "synthetic", "feedbackPercentage": "99.6", "feedbackScore": 300},
         "itemLocation": {"country": "US"}, **extra}
    if ship is not None:
        s["shippingOptions"] = [{"shippingCost": {"value": ship, "currency": "USD"}}]
    return {"summary": s, "detail": {"description": desc}, "age_minutes": age}


GOOD = item(1, "HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen", "52.00",
            desc="Powers on and boots to BIOS. Cracked LCD. No SSD.")
FOUR_CORE = item(2, "HP ProBook 445 G7 Ryzen 3 4300U for parts", "30.00")
LIQUID = item(3, "Lenovo ThinkPad L14 Gen 2 AMD Ryzen 5 PRO 5650U", "45.00", desc="Liquid damage. No power.")
UNTESTED = item(4, "Lenovo ThinkPad L14 Gen 1 AMD Ryzen 7 PRO 4750U untested", "60.00", desc="Untested, sold as-is.")


async def setup_search(conn, *, channel: bool = True) -> SearchSpec:
    ch_ids = []
    if channel:
        cur = await conn.execute("INSERT INTO notification_channels (name, url) VALUES ('phone', %s) RETURNING id",
                                 (f"ntfy+{NTFY}",))
        ch_ids = [(await cur.fetchone())["id"]]
    spec = hw_search(notify_channel_ids=ch_ids, notify_min_tier="strong")
    cur = await conn.execute(
        """INSERT INTO saved_searches (name, keywords, evaluator, requirements, max_delivered_price, listing_types,
             notify_channel_ids, notify_min_tier) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (spec.name, spec.keywords, spec.evaluator, json.dumps(spec.requirements), spec.max_delivered_price,
         spec.listing_types, ch_ids, spec.notify_min_tier))
    spec.id = (await cur.fetchone())["id"]
    return spec


def write(path, items):
    path.write_text(json.dumps(items))


async def test_upsert_dedupes_and_tracks_price_history(conn):
    l = listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U", 60, 10)
    a = await repo.upsert_listing(conn, l, store_seller=False)
    b = await repo.upsert_listing(conn, l, store_seller=False)
    assert a.is_new and not b.is_new and a.id == b.id and b.revision == a.revision
    l.price = Decimal("50")
    c = await repo.upsert_listing(conn, l, store_seller=False)
    assert c.revision == a.revision + 1 and c.price_change == Decimal("-10")
    cur = await conn.execute("SELECT count(*) AS n FROM listing_price_history WHERE listing_id=%s", (a.id,))
    assert (await cur.fetchone())["n"] == 2
    cur = await conn.execute("SELECT seller_username FROM listings WHERE id=%s", (a.id,))
    assert (await cur.fetchone())["seller_username"] is None  # not stored unless enabled


@respx.mock
async def test_poll_classifies_and_alerts_once_across_restarts(pool, conn, tmp_path):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    f = tmp_path / "items.json"
    write(f, [GOOD, FOUR_CORE, LIQUID, UNTESTED])
    S = settings()

    res = await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, S, detail_budget=6)
    assert res.new_items == 4 and res.matches == 1 and res.reviews == 1 and res.rejects == 2
    assert len(res.notified) == 1 and ntfy.call_count == 1
    sent = json.loads(ntfy.calls[0].request.content)
    assert sent["topic"] == "bh-deals" and sent["click"].startswith("https://example.invalid/itm/")
    assert sent["priority"] >= 4 and sent["title"].startswith(("DEAL FOUND —", "EXCEPTIONAL DEAL —"))
    assert "delivered" in sent["message"] and "8C/16T (verified)" in sent["message"]

    cur = await conn.execute("SELECT status, latency_ms FROM notifications")
    n = await cur.fetchone()
    assert n["status"] == "sent" and n["latency_ms"] is not None and n["latency_ms"] >= 0
    cur = await conn.execute("SELECT reject_reason FROM search_matches WHERE decision='reject' ORDER BY reject_reason")
    reasons = [r["reject_reason"] for r in await cur.fetchall()]
    assert any("cores" in r for r in reasons) and any("liquid" in r.lower() for r in reasons)

    # A fresh engine (as after a restart) must not alert or re-evaluate unchanged listings.
    res2 = await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, S, detail_budget=6)
    assert res2.new_items == 0 and res2.notified == [] and ntfy.call_count == 1
    assert res2.matches == res2.reviews == res2.rejects == 0


@respx.mock
async def test_price_drop_realerts_and_small_change_does_not(pool, conn, tmp_path):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    eng = Engine(pool, {"ebay": FixtureSource(f)}, Notifier())
    await eng.poll(spec, settings(), detail_budget=6)
    assert ntfy.call_count == 1

    small = json.loads(json.dumps(GOOD))
    small["summary"]["price"]["value"] = "50.00"  # ~3% lower delivered: below the 10% threshold
    write(f, [small])
    await eng.poll(spec, settings(), detail_budget=6)
    assert ntfy.call_count == 1

    big = json.loads(json.dumps(GOOD))
    big["summary"]["price"]["value"] = "35.00"
    write(f, [big])
    res = await eng.poll(spec, settings(), detail_budget=6)
    assert ntfy.call_count == 2 and len(res.notified) == 1
    assert json.loads(ntfy.calls[1].request.content)["title"].startswith("PRICE DROP")


@respx.mock
async def test_failed_channel_stays_pending_for_retry(pool, conn, tmp_path):
    respx.post(NTFY_ROOT).mock(return_value=httpx.Response(503))
    spec = await setup_search(conn)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, settings(), detail_budget=6)
    cur = await conn.execute("SELECT status, attempts, error FROM notifications")
    n = await cur.fetchone()
    assert n["status"] == "pending" and n["attempts"] == 1 and "phone" in n["error"]


async def test_detail_budget_zero_still_evaluates_and_flags(pool, conn, tmp_path):
    spec = await setup_search(conn, channel=False)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    res = await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, settings(), detail_budget=0)
    assert res.api_calls == 1
    cur = await conn.execute("SELECT evaluation FROM search_matches")
    ev = (await cur.fetchone())["evaluation"]
    assert "details not fetched yet (API budget)" in ev["flags"]


async def test_dashboard_only_when_no_channels(pool, conn, tmp_path):
    spec = await setup_search(conn, channel=False)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, settings(), detail_budget=6)
    cur = await conn.execute("SELECT status FROM notifications")
    assert (await cur.fetchone())["status"] == "dashboard_only"


async def test_llm_analysis_is_queued_not_awaited(pool, conn, tmp_path):
    spec = await setup_search(conn, channel=False)
    f = tmp_path / "items.json"
    write(f, [GOOD, UNTESTED])
    await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, settings(llm={"enabled": True}), detail_budget=6)
    cur = await conn.execute("SELECT count(*) AS n, bool_and(status = 'pending') AS pending FROM listing_analysis")
    r = await cur.fetchone()
    assert r["n"] == 2 and r["pending"]
    cur = await conn.execute("SELECT count(*) AS n FROM notifications")
    assert (await cur.fetchone())["n"] == 1  # the alert went out without waiting for the model


@respx.mock
async def test_hidden_listing_does_not_alert_on_a_price_drop(pool, conn, tmp_path):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    eng = Engine(pool, {"ebay": FixtureSource(f)}, Notifier())
    await eng.poll(spec, settings(), detail_budget=6)
    assert ntfy.call_count == 1
    await conn.execute("INSERT INTO hidden_listings (listing_id) SELECT id FROM listings")

    big = json.loads(json.dumps(GOOD))
    big["summary"]["price"]["value"] = "35.00"
    write(f, [big])
    res = await eng.poll(spec, settings(), detail_budget=6)
    assert ntfy.call_count == 1 and res.notified == []


@respx.mock
@pytest.mark.parametrize(
    "age_ms",
    [
        2_147_483_647,  # max signed 32-bit int
        2_147_483_648,  # first signed 32-bit overflow value
        2_160_000_000,  # 25 days exactly
    ],
)
async def test_older_listing_delivery_records_bigint_latency_on_fresh_schema(conn, age_ms):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    up = await repo.upsert_listing(conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U", 52, 10), store_seller=False)
    msg = Message("PRICE DROP — EliteBook", "Dropped to $62", "https://example.invalid/itm/1", "strong")
    nid = await claim(
        conn,
        dedupe_key=f"l{up.id}:age:{age_ms}",
        search_id=spec.id,
        listing_id=up.id,
        kind="price_drop",
        msg=msg,
        channel_ids=list(spec.notify_channel_ids),
    )
    assert nid is not None

    # Inside one transaction, PostgreSQL now() is identical for first_seen_at and deliver().
    async with conn.transaction():
        await conn.execute(
            "UPDATE listings SET first_seen_at = now() - (%s * interval '1 millisecond') WHERE id = %s",
            (age_ms, up.id),
        )
        status = await Notifier().deliver(conn, nid)

    assert status == "sent"
    assert ntfy.call_count == 1
    cur = await conn.execute("SELECT status, attempts, latency_ms, sent_at, error FROM notifications WHERE id = %s", (nid,))
    n = await cur.fetchone()
    assert n["status"] == "sent"
    assert n["attempts"] == 1
    assert n["sent_at"] is not None
    assert n["error"] is None
    assert n["latency_ms"] == age_ms

    # Downstream latency aggregation stays compatible with 64-bit values.
    perf = await ops.performance(conn)
    assert perf["rows"][0]["p50_latency"] == float(age_ms)
    assert perf["rows"][0]["p95_latency"] == float(age_ms)


@respx.mock
async def test_migration_widens_existing_schema_and_preserves_data(db_url):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    schema = "test_upgrade_hl241"
    conn = await AsyncConnection.connect(db_url, autocommit=True, row_factory=dict_row)
    try:
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(f"SET search_path TO {schema}")

        # Build the released pre-004 schema (migrations 001..003 only).
        await conn.execute(
            "CREATE TABLE schema_migrations ("
            " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        pre_004 = [(ver, sql) for ver, sql in db._migrations() if ver < "004"]
        assert [ver for ver, _ in pre_004] == ["001", "002", "003"]
        for ver, sql in pre_004:
            async with conn.transaction():
                await conn.execute(sql)
                await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (ver,))

        cur = await conn.execute(
            "SELECT data_type FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'notifications' AND column_name = 'latency_ms'",
            (schema,),
        )
        assert (await cur.fetchone())["data_type"] == "integer"

        # Seed existing production-like rows before applying the forward migration.
        spec = await setup_search(conn)
        existing_listing = await repo.upsert_listing(
            conn, listing("HP EliteBook 845 G7 Ryzen 5 PRO 4650U", 55, 10), store_seller=False
        )
        cur = await conn.execute(
            """INSERT INTO notifications (dedupe_key, search_id, listing_id, kind, tier, title, body,
                 channel_ids, status, attempts, sent_at, latency_ms)
               VALUES ('existing:sent', %s, %s, 'initial', 'strong', 'Existing alert', 'Body kept',
                 %s, 'sent', 1, now(), 1234) RETURNING id""",
            (spec.id, existing_listing.id, list(spec.notify_channel_ids)),
        )
        existing_nid = (await cur.fetchone())["id"]

        # Apply forward migration(s) and confirm idempotency.
        applied = await db.migrate(conn)
        assert "004" in applied
        assert await db.migrate(conn) == []

        cur = await conn.execute(
            "SELECT data_type FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = 'notifications' AND column_name = 'latency_ms'",
            (schema,),
        )
        assert (await cur.fetchone())["data_type"] == "bigint"

        # Existing data is preserved untouched.
        cur = await conn.execute(
            "SELECT title, body, status, attempts, latency_ms FROM notifications WHERE id = %s",
            (existing_nid,),
        )
        preserved = await cur.fetchone()
        assert preserved == {
            "title": "Existing alert",
            "body": "Body kept",
            "status": "sent",
            "attempts": 1,
            "latency_ms": 1234,
        }

        # Upgraded existing schema accepts boundary ages and preserves 25 days (2,160,000,000 ms).
        for idx, age_ms in enumerate((2_147_483_647, 2_147_483_648, 2_160_000_000), start=1):
            up = await repo.upsert_listing(
                conn, listing(f"HP EliteBook 845 G8 Ryzen 7 PRO 5850U #{idx}", 50, 10), store_seller=False
            )
            msg = Message(f"PRICE DROP #{idx}", "Body", f"https://example.invalid/itm/{idx}", "strong")
            nid = await claim(
                conn,
                dedupe_key=f"upgraded:{age_ms}",
                search_id=spec.id,
                listing_id=up.id,
                kind="price_drop",
                msg=msg,
                channel_ids=list(spec.notify_channel_ids),
            )
            assert nid is not None
            async with conn.transaction():
                await conn.execute(
                    "UPDATE listings SET first_seen_at = now() - (%s * interval '1 millisecond') WHERE id = %s",
                    (age_ms, up.id),
                )
                assert await Notifier().deliver(conn, nid) == "sent"
            cur = await conn.execute("SELECT status, attempts, latency_ms FROM notifications WHERE id = %s", (nid,))
            row = await cur.fetchone()
            assert row == {"status": "sent", "attempts": 1, "latency_ms": age_ms}

        assert ntfy.call_count == 3

        # Recovery check: standard int32-range writes remain compatible on the migrated bigint column.
        cur = await conn.execute(
            """INSERT INTO notifications (dedupe_key, search_id, listing_id, kind, tier, title, body,
                 channel_ids, status, attempts, sent_at, latency_ms)
               VALUES ('compat:int32', %s, %s, 'initial', 'strong', 'Recent alert', 'Compat',
                 %s, 'sent', 1, now(), (500)::int) RETURNING latency_ms""",
            (spec.id, existing_listing.id, list(spec.notify_channel_ids)),
        )
        assert (await cur.fetchone())["latency_ms"] == 500
    finally:
        await conn.execute("SET search_path TO public")
        await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await conn.close()
