"""Worker background jobs against a real PostgreSQL."""

from __future__ import annotations

import json

import httpx
import respx

from bargain_hunter import llm, repo
from bargain_hunter.engine import Engine
from bargain_hunter.notify import Message, Notifier, claim
from bargain_hunter.sources.fixture import FixtureSource
from bargain_hunter.worker import Worker

from helpers import listing, settings
from test_pipeline_db import GOOD, NTFY_ROOT, setup_search, write

OLLAMA = "http://llm.test/api/chat"  # the default transport: Ollama's own endpoint
OPENAI = "http://llm.test/v1/chat/completions"  # the portable one


def _native(reply: dict) -> httpx.Response:
    return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})


async def _poll(pool, spec, f, **over):
    return await Engine(pool, {"ebay": FixtureSource(f)}, Notifier()).poll(spec, settings(**over), detail_budget=6)


def test_parse_reply_strips_thinking_and_clamps():
    out = llm.parse_reply('<think>hmm {"x":1}</think> {"board_functional_probability": 1.7, "concerns": ["hinge"]}')
    assert out["board_functional_probability"] == 1.0 and out["provenance"] == "ai-inferred"


@respx.mock
async def test_analysis_runs_from_queue_and_flags_concerns(pool, conn, tmp_path):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    model = respx.post(OLLAMA).mock(return_value=_native({
        "summary": "Board likely fine; screen needs replacing.", "board_functional_probability": 0.3,
        "concerns": ["seller mentions intermittent boot"], "hardware_id_confidence": 0.9}))
    spec = await setup_search(conn)
    await conn.execute("INSERT INTO settings (key, value) VALUES ('llm', %s)",
                       (json.dumps({"enabled": True, "base_url": "http://llm.test/v1"}),))
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await _poll(pool, spec, f, llm={"enabled": True})
    assert ntfy.call_count == 1  # initial alert already sent before any model call
    assert model.call_count == 0

    w = Worker(pool, {"ebay": FixtureSource(f)})
    assert await w.analyse_once()
    assert model.call_count == 1
    cur = await conn.execute("SELECT status, result, model FROM listing_analysis")
    a = await cur.fetchone()
    assert a["status"] == "done" and a["result"]["provenance"] == "ai-inferred"
    assert ntfy.call_count == 2
    assert json.loads(ntfy.calls[1].request.content)["title"].startswith("UPDATED")
    assert not await w.analyse_once()  # queue empty


@respx.mock
async def test_concerns_the_model_agrees_with_do_not_re_alert(pool, conn, tmp_path):
    """The model worries about nearly every listing; only a downgrade against the
    deterministic claim is worth waking the buyer a second time."""
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    respx.post(OLLAMA).mock(return_value=_native({
        "summary": "Board likely fine.", "board_functional_probability": 0.9,
        "concerns": ["Condition is listed as 'For parts or not working'"]}))
    spec = await setup_search(conn)
    await conn.execute("INSERT INTO settings (key, value) VALUES ('llm', %s)",
                       (json.dumps({"enabled": True, "base_url": "http://llm.test/v1"}),))
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await _poll(pool, spec, f, llm={"enabled": True})
    assert ntfy.call_count == 1
    assert await Worker(pool, {"ebay": FixtureSource(f)}).analyse_once()
    assert ntfy.call_count == 1
    cur = await conn.execute("SELECT status FROM listing_analysis")
    assert (await cur.fetchone())["status"] == "done"  # recorded, just not pushed


async def test_analysis_disabled_does_nothing(pool, conn, tmp_path):
    w = Worker(pool, {})
    assert not await w.analyse_once()


@respx.mock
async def test_openai_transport_is_used_when_configured(pool, conn, tmp_path):
    """llama-server and compatible services have no think switch, so the portable route stays."""
    native = respx.post(OLLAMA)
    openai = respx.post(OPENAI).mock(return_value=httpx.Response(200, json={"choices": [{
        "message": {"content": json.dumps({"board_functional_probability": 0.8, "concerns": []})}}]}))
    spec = await setup_search(conn, channel=False)
    await conn.execute("INSERT INTO settings (key, value) VALUES ('llm', %s)",
                       (json.dumps({"enabled": True, "base_url": "http://llm.test/v1",
                                    "transport": "openai"}),))
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await _poll(pool, spec, f, llm={"enabled": True, "transport": "openai"})
    assert await Worker(pool, {}).analyse_once()
    assert openai.call_count == 1 and native.call_count == 0
    cur = await conn.execute("SELECT status FROM listing_analysis")
    assert (await cur.fetchone())["status"] == "done"


@respx.mock
async def test_model_failure_is_recorded_not_fatal(pool, conn, tmp_path):
    respx.post(OLLAMA).mock(return_value=httpx.Response(500))
    spec = await setup_search(conn, channel=False)
    await conn.execute("INSERT INTO settings (key, value) VALUES ('llm', %s)",
                       (json.dumps({"enabled": True, "base_url": "http://llm.test/v1"}),))
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await _poll(pool, spec, f, llm={"enabled": True})
    assert await Worker(pool, {}).analyse_once()
    cur = await conn.execute("SELECT status, error FROM listing_analysis")
    a = await cur.fetchone()
    assert a["status"] == "failed" and "HTTPStatusError" in a["error"]


@respx.mock
async def test_watchlist_refresh_alerts_on_drop_and_marks_ended(pool, conn, tmp_path):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await _poll(pool, spec, f)
    await conn.execute("INSERT INTO watchlist (listing_id) VALUES (1)")
    cheaper = json.loads(json.dumps(GOOD))
    cheaper["summary"]["price"]["value"] = "30.00"
    write(f, [cheaper])
    w = Worker(pool, {"ebay": FixtureSource(f)})
    assert await w.refresh_watchlist_once() == 1
    assert ntfy.call_count == 2
    sent = json.loads(ntfy.calls[1].request.content)
    assert sent["title"].startswith("PRICE DROP") and "watchlist" in sent["message"]

    cheaper["ended"] = True
    write(f, [cheaper])
    await conn.execute("UPDATE watchlist SET last_refreshed_at = NULL")
    await w.refresh_watchlist_once()
    cur = await conn.execute("SELECT status FROM listings WHERE id=1")
    assert (await cur.fetchone())["status"] == "ended"


async def test_maintenance_retention(pool, conn, tmp_path):
    spec = await setup_search(conn, channel=False)
    f = tmp_path / "items.json"
    from test_pipeline_db import FOUR_CORE, LIQUID
    write(f, [GOOD, FOUR_CORE, LIQUID])
    await _poll(pool, spec, f)
    # Age everything: GOOD (a match) ended long ago but is watched; the rejects are stale.
    await conn.execute("UPDATE listings SET last_seen_at = now() - interval '30 days', first_seen_at = now() - interval '30 days'")
    await conn.execute("UPDATE listings SET status='ended' WHERE id=1")
    await conn.execute("INSERT INTO watchlist (listing_id) VALUES (1)")
    await Worker(pool, {}).maintenance_once()
    cur = await conn.execute("SELECT id, status, description, raw FROM listings ORDER BY id")
    rows = await cur.fetchall()
    assert [r["id"] for r in rows] == [1]  # stale rejects deleted
    assert rows[0]["description"] is None and rows[0]["raw"] is None  # eBay content stripped
    cur = await conn.execute("SELECT name FROM heartbeats")
    assert [r["name"] for r in await cur.fetchall()] == ["maintenance"]


@respx.mock
async def test_retry_delivers_pending(pool, conn, tmp_path):
    route = respx.post(NTFY_ROOT).mock(side_effect=[httpx.Response(503), httpx.Response(200)])
    spec = await setup_search(conn)
    f = tmp_path / "items.json"
    write(f, [GOOD])
    await _poll(pool, spec, f)
    cur = await conn.execute("SELECT id, status FROM notifications")
    n = await cur.fetchone()
    assert n["status"] == "pending"
    assert await Notifier().deliver(conn, n["id"]) == "sent"
    assert route.call_count == 2


@respx.mock
async def test_retry_sweep_delivers_old_listing_once_and_unblocks_next_pending(pool, conn):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    old_listing = await repo.upsert_listing(
        conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U old", 45, 10), store_seller=False
    )
    fresh_listing = await repo.upsert_listing(
        conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U new", 48, 10), store_seller=False
    )
    await conn.execute(
        "UPDATE listings SET first_seen_at = now() - interval '25 days' WHERE id = %s",
        (old_listing.id,),
    )

    old_nid = await claim(
        conn,
        dedupe_key=f"l{old_listing.id}:drop:55",
        search_id=spec.id,
        listing_id=old_listing.id,
        kind="price_drop",
        msg=Message("PRICE DROP — Old listing", "Body", "https://example.invalid/itm/old", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    fresh_nid = await claim(
        conn,
        dedupe_key=f"l{fresh_listing.id}:initial",
        search_id=spec.id,
        listing_id=fresh_listing.id,
        kind="initial",
        msg=Message("DEAL FOUND — New listing", "Body", "https://example.invalid/itm/new", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    await conn.execute("UPDATE notifications SET created_at = now() - interval '1 minute'")

    worker = Worker(pool, {})
    assert await worker.retry_once() == 2
    assert ntfy.call_count == 2

    cur = await conn.execute(
        "SELECT id, status, attempts, latency_ms, sent_at FROM notifications ORDER BY id"
    )
    rows = await cur.fetchall()
    assert rows[0]["id"] == old_nid
    assert rows[0]["status"] == "sent"
    assert rows[0]["attempts"] == 1
    assert rows[0]["sent_at"] is not None
    assert rows[0]["latency_ms"] >= 2_160_000_000
    assert rows[1]["id"] == fresh_nid
    assert rows[1]["status"] == "sent"
    assert rows[1]["attempts"] == 1

    # Next sweep selects no sent rows and does not re-send.
    assert await worker.retry_once() == 0
    assert ntfy.call_count == 2

    # Another pending alert added later proceeds normally while sent rows remain untouched.
    later_nid = await claim(
        conn,
        dedupe_key=f"l{fresh_listing.id}:drop:40",
        search_id=spec.id,
        listing_id=fresh_listing.id,
        kind="price_drop",
        msg=Message("PRICE DROP — Later alert", "Body", "https://example.invalid/itm/later", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    await conn.execute("UPDATE notifications SET created_at = now() - interval '1 minute' WHERE id = %s", (later_nid,))
    assert await worker.retry_once() == 1
    assert ntfy.call_count == 3
    cur = await conn.execute("SELECT status, attempts FROM notifications WHERE id = %s", (old_nid,))
    assert await cur.fetchone() == {"status": "sent", "attempts": 1}
    cur = await conn.execute("SELECT status, attempts FROM notifications WHERE id = %s", (later_nid,))
    assert await cur.fetchone() == {"status": "sent", "attempts": 1}


@respx.mock
async def test_retry_sweep_isolates_unexpected_row_error_from_other_pending(pool, conn):
    ntfy = respx.post(NTFY_ROOT).mock(return_value=httpx.Response(200))
    spec = await setup_search(conn)
    first = await repo.upsert_listing(
        conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U first", 45, 10), store_seller=False
    )
    second = await repo.upsert_listing(
        conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U second", 46, 10), store_seller=False
    )
    first_nid = await claim(
        conn,
        dedupe_key=f"l{first.id}:initial",
        search_id=spec.id,
        listing_id=first.id,
        kind="initial",
        msg=Message("DEAL FOUND — First", "Body", "https://example.invalid/itm/1", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    second_nid = await claim(
        conn,
        dedupe_key=f"l{second.id}:initial",
        search_id=spec.id,
        listing_id=second.id,
        kind="initial",
        msg=Message("DEAL FOUND — Second", "Body", "https://example.invalid/itm/2", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    await conn.execute("UPDATE notifications SET created_at = now() - interval '1 minute'")

    class FlakyNotifier(Notifier):
        async def deliver(self, db_conn, notification_id: int) -> str:
            if notification_id == first_nid:
                raise RuntimeError("simulated per-row database failure")
            return await super().deliver(db_conn, notification_id)

    worker = Worker(pool, {}, notifier=FlakyNotifier())
    assert await worker.retry_once() == 1
    assert ntfy.call_count == 1
    cur = await conn.execute("SELECT status, attempts FROM notifications WHERE id = %s", (first_nid,))
    assert await cur.fetchone() == {"status": "pending", "attempts": 0}
    cur = await conn.execute("SELECT status, attempts FROM notifications WHERE id = %s", (second_nid,))
    assert await cur.fetchone() == {"status": "sent", "attempts": 1}


@respx.mock
async def test_true_channel_failure_stays_retryable_until_max_attempts(pool, conn):
    ntfy = respx.post(NTFY_ROOT).mock(
        side_effect=[
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(503),
        ]
    )
    spec = await setup_search(conn)
    up = await repo.upsert_listing(
        conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U retry", 45, 10), store_seller=False
    )
    nid = await claim(
        conn,
        dedupe_key=f"l{up.id}:initial",
        search_id=spec.id,
        listing_id=up.id,
        kind="initial",
        msg=Message("DEAL FOUND — Retry", "Body", "https://example.invalid/itm/retry", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    await conn.execute("UPDATE notifications SET created_at = now() - interval '1 minute' WHERE id = %s", (nid,))

    worker = Worker(pool, {})
    for expected_attempts in (1, 2, 3, 4):
        assert await worker.retry_once() == 1
        cur = await conn.execute("SELECT status, attempts, sent_at, latency_ms, error FROM notifications WHERE id = %s", (nid,))
        row = await cur.fetchone()
        assert row["status"] == "pending"
        assert row["attempts"] == expected_attempts
        assert row["sent_at"] is None
        assert row["latency_ms"] is None
        assert "phone" in (row["error"] or "")

    # Fifth failure marks the notification failed and removes it from further retry sweeps.
    assert await worker.retry_once() == 1
    cur = await conn.execute("SELECT status, attempts FROM notifications WHERE id = %s", (nid,))
    assert await cur.fetchone() == {"status": "failed", "attempts": 5}
    assert await worker.retry_once() == 0
    assert ntfy.call_count == 5


@respx.mock
async def test_channel_failure_recovers_on_retry_for_older_listing(pool, conn):
    ntfy = respx.post(NTFY_ROOT).mock(side_effect=[httpx.Response(503), httpx.Response(200)])
    spec = await setup_search(conn)
    up = await repo.upsert_listing(
        conn, listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U recover", 45, 10), store_seller=False
    )
    await conn.execute("UPDATE listings SET first_seen_at = now() - interval '25 days' WHERE id = %s", (up.id,))
    nid = await claim(
        conn,
        dedupe_key=f"l{up.id}:drop:55",
        search_id=spec.id,
        listing_id=up.id,
        kind="price_drop",
        msg=Message("PRICE DROP — Recover", "Body", "https://example.invalid/itm/recover", "strong"),
        channel_ids=list(spec.notify_channel_ids),
    )
    await conn.execute("UPDATE notifications SET created_at = now() - interval '1 minute' WHERE id = %s", (nid,))

    worker = Worker(pool, {})
    assert await worker.retry_once() == 1
    cur = await conn.execute("SELECT status, attempts, latency_ms FROM notifications WHERE id = %s", (nid,))
    assert await cur.fetchone() == {"status": "pending", "attempts": 1, "latency_ms": None}

    assert await worker.retry_once() == 1
    cur = await conn.execute("SELECT status, attempts, latency_ms, error FROM notifications WHERE id = %s", (nid,))
    row = await cur.fetchone()
    assert row["status"] == "sent"
    assert row["attempts"] == 2
    assert row["error"] is None
    assert row["latency_ms"] >= 2_160_000_000
    assert await worker.retry_once() == 0
    assert ntfy.call_count == 2
