"""SQL for the engine. Kept in one place so the pipeline reads as logic."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection

from bargain_hunter.models import Evaluation, Listing

# eBay resets daily call limits on Pacific time (best available information).
QUOTA_TZ = ZoneInfo("America/Los_Angeles")


def quota_day(now: datetime | None = None) -> date:
    return (now or datetime.now(QUOTA_TZ)).astimezone(QUOTA_TZ).date()


@dataclass
class Upserted:
    id: int
    is_new: bool
    revision: int
    first_seen_at: datetime
    price_change: Decimal | None  # new delivered - old delivered, when it changed


_PRICE_FIELDS = ("price", "shipping_cost", "current_bid")


async def upsert_listing(conn: AsyncConnection, l: Listing, *, store_seller: bool, keep_raw: bool = True) -> Upserted:
    """Insert or refresh a listing. A change to price, shipping or current bid
    bumps ``revision`` and appends to price history; other refreshes only
    move ``last_seen_at``."""
    seller = l.seller_username if store_seller else None
    cur = await conn.execute(
        "SELECT id, price, shipping_cost, current_bid, revision, first_seen_at, details_fetched_at"
        " FROM listings WHERE source = %s AND source_item_id = %s FOR UPDATE",
        (l.source, l.source_item_id),
    )
    row = await cur.fetchone()
    raw = json.dumps(l.raw) if keep_raw and l.raw else None
    if row is None:
        cur = await conn.execute(
            """INSERT INTO listings (source, source_item_id, title, url, image_url, image_urls, condition, condition_id,
                 condition_description, description, aspects, category_ids, buying_options, currency, price, shipping_cost,
                 shipping_known, current_bid, bid_count, seller_username, seller_feedback_pct, seller_feedback_score,
                 location_country, location_postal, location_city, item_created_at, item_end_at, details_fetched_at, raw)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                 CASE WHEN %s THEN now() END, %s::jsonb)
               ON CONFLICT (source, source_item_id) DO NOTHING
               RETURNING id, revision, first_seen_at""",
            (l.source, l.source_item_id, l.title, l.url, l.image_url, l.image_urls, l.condition, l.condition_id,
             l.condition_description, l.description, json.dumps(l.aspects), l.category_ids, l.buying_options, l.currency,
             l.price, l.shipping_cost, l.shipping_known, l.current_bid, l.bid_count, seller, l.seller_feedback_pct,
             l.seller_feedback_score, l.location_country, l.location_postal, l.location_city, l.item_created_at,
             l.item_end_at, l.details_fetched, raw),
        )
        new = await cur.fetchone()
        if new is None:  # lost a race with another writer; treat as existing
            return await upsert_listing(conn, l, store_seller=store_seller, keep_raw=keep_raw)
        await conn.execute(
            "INSERT INTO listing_price_history (listing_id, price, shipping_cost, current_bid) VALUES (%s,%s,%s,%s)",
            (new["id"], l.price, l.shipping_cost, l.current_bid),
        )
        return Upserted(new["id"], True, new["revision"], new["first_seen_at"], None)

    old_delivered = (row["current_bid"] if l.is_auction and row["current_bid"] is not None else row["price"] or 0) + (row["shipping_cost"] or 0)
    changed = (row["price"], row["shipping_cost"], row["current_bid"]) != (l.price, l.shipping_cost, l.current_bid)
    # A summary without shipping must not erase shipping learned from details.
    if not l.shipping_known and row["shipping_cost"] is not None:
        l.shipping_cost, l.shipping_known = row["shipping_cost"], True
        changed = (row["price"], row["current_bid"]) != (l.price, l.current_bid)
    details = l.details_fetched
    cur = await conn.execute(
        """UPDATE listings SET title=%s, url=%s, image_url=COALESCE(%s, image_url),
             image_urls=CASE WHEN %s THEN %s ELSE image_urls END,
             condition=%s, condition_id=%s,
             condition_description=COALESCE(%s, condition_description),
             description=CASE WHEN %s THEN %s ELSE COALESCE(description, %s) END,
             aspects=CASE WHEN %s THEN %s::jsonb ELSE aspects END,
             buying_options=%s, price=%s, shipping_cost=%s, shipping_known=%s, current_bid=%s, bid_count=%s,
             seller_username=COALESCE(%s, seller_username), seller_feedback_pct=%s, seller_feedback_score=%s,
             item_end_at=COALESCE(%s, item_end_at), status='active', last_seen_at=now(),
             details_fetched_at=CASE WHEN %s THEN now() ELSE details_fetched_at END,
             raw=COALESCE(%s::jsonb, raw),
             revision = revision + CASE WHEN %s THEN 1 ELSE 0 END,
             last_changed_at = CASE WHEN %s THEN now() ELSE last_changed_at END
           WHERE id=%s RETURNING revision""",
        (l.title, l.url, l.image_url, details, l.image_urls, l.condition, l.condition_id, l.condition_description,
         details, l.description, l.description, details, json.dumps(l.aspects), l.buying_options, l.price, l.shipping_cost,
         l.shipping_known, l.current_bid, l.bid_count, seller, l.seller_feedback_pct, l.seller_feedback_score,
         l.item_end_at, details, raw, changed or details, changed, row["id"]),
    )
    rev = (await cur.fetchone())["revision"]
    delta = None
    if changed:
        await conn.execute(
            "INSERT INTO listing_price_history (listing_id, price, shipping_cost, current_bid) VALUES (%s,%s,%s,%s)"
            " ON CONFLICT DO NOTHING",
            (row["id"], l.price, l.shipping_cost, l.current_bid),
        )
        delta = (l.delivered_price or Decimal(0)) - old_delivered
    return Upserted(row["id"], False, rev, row["first_seen_at"], delta)


async def match_state(conn: AsyncConnection, search_id: int, listing_id: int) -> dict[str, Any] | None:
    cur = await conn.execute(
        "SELECT evaluated_revision, decision, tier, score FROM search_matches WHERE search_id=%s AND listing_id=%s",
        (search_id, listing_id),
    )
    return await cur.fetchone()


async def record_evaluation(conn: AsyncConnection, search_id: int, listing_id: int, revision: int, ev: Evaluation) -> None:
    await conn.execute(
        """INSERT INTO search_matches (search_id, listing_id, evaluated_revision, decision, tier, score, reject_reason, evaluation)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
           ON CONFLICT (search_id, listing_id) DO UPDATE SET evaluated_at=now(),
             evaluated_revision=EXCLUDED.evaluated_revision, decision=EXCLUDED.decision, tier=EXCLUDED.tier,
             score=EXCLUDED.score, reject_reason=EXCLUDED.reject_reason, evaluation=EXCLUDED.evaluation""",
        (search_id, listing_id, revision, ev.decision, ev.tier, ev.score, ev.reject_reason, json.dumps(ev.to_json(), default=str)),
    )


async def add_api_calls(conn: AsyncConnection, source: str, n: int) -> None:
    if n:
        await conn.execute(
            "INSERT INTO api_usage (source, day, calls) VALUES (%s,%s,%s)"
            " ON CONFLICT (source, day) DO UPDATE SET calls = api_usage.calls + EXCLUDED.calls",
            (source, quota_day(), n),
        )


async def calls_today(conn: AsyncConnection, source: str) -> int:
    cur = await conn.execute("SELECT calls FROM api_usage WHERE source=%s AND day=%s", (source, quota_day()))
    r = await cur.fetchone()
    return r["calls"] if r else 0


async def heartbeat(conn: AsyncConnection, name: str, info: dict[str, Any] | None = None) -> None:
    await conn.execute(
        "INSERT INTO heartbeats (name, at, info) VALUES (%s, now(), %s::jsonb)"
        " ON CONFLICT (name) DO UPDATE SET at = now(), info = EXCLUDED.info",
        (name, json.dumps(info or {}, default=str)),
    )


async def hydrate_details(conn: AsyncConnection, listing_id: int, l: Listing) -> None:
    """Carry previously fetched details onto a fresh search summary so a price
    change does not cost another getItem call."""
    cur = await conn.execute(
        "SELECT description, aspects, condition_description, image_urls, details_fetched_at FROM listings WHERE id=%s",
        (listing_id,),
    )
    r = await cur.fetchone()
    if r and r["details_fetched_at"]:
        l.description = r["description"] or l.description
        l.aspects = r["aspects"] or l.aspects
        l.condition_description = r["condition_description"] or l.condition_description
        l.image_urls = r["image_urls"] or l.image_urls
        l.details_fetched = True
