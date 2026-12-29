"""Reads and writes shared by the HTML dashboard and the JSON API, so both
surfaces apply the same rules. Every function takes an open connection."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from psycopg import AsyncConnection

from bargain_hunter import db
from bargain_hunter.settings import DEFAULTS, save_section

DELIVERED_SQL = ("(COALESCE(CASE WHEN 'AUCTION' = ANY(l.buying_options) AND NOT 'FIXED_PRICE' = ANY(l.buying_options)"
                 " AND l.current_bid IS NOT NULL THEN l.current_bid ELSE l.price END, 0) + COALESCE(l.shipping_cost, 0)) AS delivered")
FEEDBACK = ("good", "false_positive")
OUTCOME_DECISIONS = ("purchased", "rejected", "missed")


def _sqlval(v: Any) -> Any:
    return json.dumps(v) if isinstance(v, dict) else v


# ---- reads -------------------------------------------------------------------

async def feed_rows(c: AsyncConnection, *, tier: str = "", search: int = 0, show: str = "deals",
                    limit: int = 150) -> list[dict[str, Any]]:
    # Hidden listings show only under show=hidden, whatever their decision.
    where = (["h.listing_id IS NOT NULL"] if show == "hidden"
             else ["m.decision = 'reject'", "h.listing_id IS NULL"] if show == "rejected"
             else ["m.decision <> 'reject'", "h.listing_id IS NULL"])
    args: list[Any] = []
    if tier:
        where.append("m.tier = %s")
        args.append(tier)
    if search:
        where.append("m.search_id = %s")
        args.append(search)
    cur = await c.execute(
        f"""SELECT DISTINCT ON (l.id) l.*, {DELIVERED_SQL}, m.search_id, m.decision, m.tier, m.score, m.reject_reason, m.evaluation,
              m.evaluated_at, m.feedback, s.name AS search_name, (w.listing_id IS NOT NULL) AS watched,
              (h.listing_id IS NOT NULL) AS hidden
            FROM search_matches m JOIN listings l ON l.id = m.listing_id JOIN saved_searches s ON s.id = m.search_id
            LEFT JOIN watchlist w ON w.listing_id = l.id LEFT JOIN hidden_listings h ON h.listing_id = l.id
            WHERE {' AND '.join(where)} ORDER BY l.id, m.score DESC NULLS LAST""", args)
    # Newest first; listings found in the same minute (one poll) by score.
    return sorted(await cur.fetchall(), key=lambda r: (r["first_seen_at"].replace(second=0, microsecond=0),
                                                         r["score"] or -1), reverse=True)[:limit]


async def listing_bundle(c: AsyncConnection, lid: int) -> dict[str, Any] | None:
    cur = await c.execute(f"SELECT l.*, {DELIVERED_SQL}, (w.listing_id IS NOT NULL) AS watched, w.note AS watch_note, w.target_price,"
                          " EXISTS (SELECT 1 FROM hidden_listings h WHERE h.listing_id = l.id) AS hidden"
                          " FROM listings l LEFT JOIN watchlist w ON w.listing_id = l.id WHERE l.id = %s", (lid,))
    listing = await cur.fetchone()
    if not listing:
        return None
    cur = await c.execute("SELECT m.*, s.name AS search_name FROM search_matches m JOIN saved_searches s ON s.id = m.search_id"
                          " WHERE m.listing_id = %s ORDER BY m.score DESC NULLS LAST", (lid,))
    matches = await cur.fetchall()
    cur = await c.execute("SELECT * FROM listing_price_history WHERE listing_id = %s ORDER BY observed_at", (lid,))
    history = await cur.fetchall()
    cur = await c.execute("SELECT * FROM listing_analysis WHERE listing_id = %s ORDER BY id DESC", (lid,))
    analyses = await cur.fetchall()
    cur = await c.execute("SELECT * FROM notifications WHERE listing_id = %s ORDER BY id", (lid,))
    notes = await cur.fetchall()
    cur = await c.execute("SELECT * FROM outcomes WHERE listing_id = %s", (lid,))
    outcome = await cur.fetchone()
    return {"listing": listing, "matches": matches, "history": history, "analyses": analyses, "notes": notes, "outcome": outcome}


async def searches_with_counts(c: AsyncConnection) -> list[dict[str, Any]]:
    cur = await c.execute(
        """SELECT s.*, (SELECT count(*) FROM search_matches m WHERE m.search_id = s.id AND m.decision='match') AS n_match,
             (SELECT count(*) FROM search_matches m WHERE m.search_id = s.id AND m.decision='review') AS n_review
           FROM saved_searches s ORDER BY s.enabled DESC, s.priority, s.name""")
    return await cur.fetchall()


async def watchlist_rows(c: AsyncConnection) -> list[dict[str, Any]]:
    cur = await c.execute(
        f"""SELECT l.*, {DELIVERED_SQL}, w.note, w.target_price, w.added_at, w.last_refreshed_at,
             (SELECT h.price + COALESCE(h.shipping_cost, 0) FROM listing_price_history h WHERE h.listing_id = l.id
              ORDER BY observed_at LIMIT 1) AS first_delivered,
             (SELECT max(m.score) FROM search_matches m WHERE m.listing_id = l.id) AS score
           FROM watchlist w JOIN listings l ON l.id = w.listing_id ORDER BY w.added_at DESC""")
    return await cur.fetchall()


async def performance(c: AsyncConnection) -> dict[str, Any]:
    cur = await c.execute(
        """SELECT s.id, s.name, s.enabled, s.poll_interval_s, s.last_success_at, s.last_error, s.next_run_at,
             count(r.*) FILTER (WHERE r.started_at > now() - interval '24 hours') AS runs_24h,
             count(r.*) FILTER (WHERE r.error IS NOT NULL AND r.started_at > now() - interval '24 hours') AS errors_24h,
             coalesce(sum(r.api_calls) FILTER (WHERE r.started_at > now() - interval '24 hours'), 0) AS calls_24h,
             coalesce(sum(r.new_items) FILTER (WHERE r.started_at > now() - interval '24 hours'), 0) AS new_24h,
             (SELECT count(*) FROM search_matches m WHERE m.search_id = s.id AND m.decision = 'match') AS matches,
             (SELECT count(*) FROM search_matches m WHERE m.search_id = s.id AND m.decision = 'review') AS reviews,
             (SELECT count(*) FROM search_matches m WHERE m.search_id = s.id AND m.decision = 'reject') AS rejects,
             (SELECT count(*) FROM search_matches m WHERE m.search_id = s.id AND m.feedback = 'false_positive') AS false_pos,
             (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY n.latency_ms) FROM notifications n
               WHERE n.search_id = s.id AND n.latency_ms IS NOT NULL) AS p50_latency,
             (SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY n.latency_ms) FROM notifications n
               WHERE n.search_id = s.id AND n.latency_ms IS NOT NULL) AS p95_latency
           FROM saved_searches s LEFT JOIN poll_runs r ON r.search_id = s.id
           GROUP BY s.id ORDER BY s.name""")
    rows = await cur.fetchall()
    cur = await c.execute(
        """SELECT reject_reason, count(*) AS n FROM search_matches WHERE decision = 'reject'
           GROUP BY 1 ORDER BY 2 DESC LIMIT 15""")
    reasons = await cur.fetchall()
    cur = await c.execute(
        """WITH first_poll AS (SELECT search_id, min(started_at) AS t FROM poll_runs GROUP BY 1),
             seen AS (SELECT l.id, min(l.first_seen_at) AS seen_at, l.item_created_at,
                        min(fp.t) AS polling_since
                      FROM listings l
                      JOIN search_matches m ON m.listing_id = l.id
                      JOIN first_poll fp ON fp.search_id = m.search_id
                      WHERE l.item_created_at IS NOT NULL
                      GROUP BY l.id, l.item_created_at)
           SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY extract(epoch FROM seen_at - item_created_at)) AS p50,
                 percentile_cont(0.9) WITHIN GROUP (ORDER BY extract(epoch FROM seen_at - item_created_at)) AS p90,
                 count(*) AS n
           FROM seen
           WHERE item_created_at >= polling_since
             AND seen_at > now() - interval '7 days'""")
    lag = await cur.fetchone()
    usage = await cur.fetchall()
    cur = await c.execute("SELECT * FROM heartbeats ORDER BY name")
    beats = await cur.fetchall()
    cur = await c.execute("SELECT * FROM source_state")
    srcs = await cur.fetchall()
    cur = await c.execute(
        """SELECT o.decision, o.booted, count(*) AS n, avg(o.purchase_price + coalesce(o.extra_costs, 0)) AS avg_cost
           FROM outcomes o GROUP BY 1, 2 ORDER BY 1, 2""")
    outcomes = await cur.fetchall()
    return {"rows": rows, "reasons": reasons, "lag": lag, "usage": usage, "beats": beats, "srcs": srcs, "outcomes": outcomes}


# ---- saved searches ----------------------------------------------------------

async def save_search(c: AsyncConnection, values: dict[str, Any], sid: int | None = None) -> int | None:
    """Insert, or update ``sid``. Returns the id, or None when ``sid`` does not exist."""
    cols = list(values)
    if sid:
        sets = ", ".join(f"{k} = %s" for k in cols)
        cur = await c.execute(f"UPDATE saved_searches SET {sets}, updated_at = now(), next_run_at = now(),"
                              " paused_reason = CASE WHEN %s THEN NULL ELSE paused_reason END WHERE id = %s RETURNING id",
                              [*(_sqlval(values[k]) for k in cols), values["enabled"], sid])
        if not await cur.fetchone():
            return None
        # New rules apply to listings already seen too: the next poll
        # re-evaluates them (alerts stay deduplicated).
        await c.execute("UPDATE search_matches SET evaluated_revision = 0 WHERE search_id = %s", (sid,))
    else:
        cur = await c.execute(
            f"INSERT INTO saved_searches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            [_sqlval(values[k]) for k in cols])
        sid = (await cur.fetchone())["id"]
    await db.notify_config_changed(c, f"search:{sid}")
    return sid


async def set_search_enabled(c: AsyncConnection, sid: int, enabled: bool | None = None) -> bool:
    """Set (or, with None, flip) a search's enabled flag; clears any automatic pause."""
    cur = await c.execute("UPDATE saved_searches SET enabled = COALESCE(%s, NOT enabled), paused_reason = NULL,"
                          " next_run_at = now(), updated_at = now() WHERE id = %s RETURNING id", (enabled, sid))
    if not await cur.fetchone():
        return False
    await db.notify_config_changed(c, f"search:{sid}")
    return True


async def clone_search(c: AsyncConnection, sid: int) -> int | None:
    cur = await c.execute(
        """INSERT INTO saved_searches (name, description, source, enabled, keywords, exclude_keywords, category_ids,
             listing_types, condition_ids, max_delivered_price, item_location_country, seller_min_feedback_pct,
             seller_min_feedback_score, seller_exclude, poll_interval_s, priority, evaluator, requirements,
             notify_channel_ids, notify_min_tier, notify_min_score, price_drop_alert_pct, expires_at, pause_after_matches)
           SELECT name || ' (copy ' || to_char(now(), 'HH24MISS') || ')', description, source, false, keywords,
             exclude_keywords, category_ids, listing_types, condition_ids, max_delivered_price, item_location_country,
             seller_min_feedback_pct, seller_min_feedback_score, seller_exclude, poll_interval_s, priority, evaluator,
             requirements, notify_channel_ids, notify_min_tier, notify_min_score, price_drop_alert_pct, expires_at,
             pause_after_matches FROM saved_searches WHERE id = %s RETURNING id""", (sid,))
    new = await cur.fetchone()
    return new["id"] if new else None


async def delete_search(c: AsyncConnection, sid: int) -> bool:
    cur = await c.execute("DELETE FROM saved_searches WHERE id = %s RETURNING id", (sid,))
    if not await cur.fetchone():
        return False
    await db.notify_config_changed(c, f"search:{sid}")
    return True


async def run_search_now(c: AsyncConnection, sid: int) -> bool:
    cur = await c.execute("UPDATE saved_searches SET next_run_at = now() WHERE id = %s RETURNING id", (sid,))
    if not await cur.fetchone():
        return False
    await db.notify_config_changed(c, f"run:{sid}")
    return True


# ---- listings ----------------------------------------------------------------

async def listing_exists(c: AsyncConnection, lid: int) -> bool:
    cur = await c.execute("SELECT 1 FROM listings WHERE id = %s", (lid,))
    return await cur.fetchone() is not None


async def set_watch(c: AsyncConnection, lid: int, on: bool, note: str = "", target_price: Decimal | None = None) -> None:
    if on:
        await c.execute("INSERT INTO watchlist (listing_id, note, target_price) VALUES (%s,%s,%s)"
                        " ON CONFLICT (listing_id) DO UPDATE SET note=EXCLUDED.note, target_price=EXCLUDED.target_price",
                        (lid, note, target_price))
    else:
        await c.execute("DELETE FROM watchlist WHERE listing_id = %s", (lid,))


async def set_hidden(c: AsyncConnection, lid: int, hidden: bool) -> None:
    if hidden:
        await c.execute("INSERT INTO hidden_listings (listing_id) VALUES (%s) ON CONFLICT DO NOTHING", (lid,))
    else:
        await c.execute("DELETE FROM hidden_listings WHERE listing_id = %s", (lid,))


async def set_feedback(c: AsyncConnection, lid: int, search_id: int, value: str | None) -> bool:
    cur = await c.execute("UPDATE search_matches SET feedback = %s WHERE listing_id=%s AND search_id=%s RETURNING listing_id",
                          (value if value in FEEDBACK else None, lid, search_id))
    return await cur.fetchone() is not None


OUTCOME_FIELDS = ("decision", "purchase_price", "extra_costs", "arrival_condition", "booted", "actual_ram_gb", "linux_ok",
                  "benchmark", "idle_watts", "load_watts", "reliability_note", "notes")


async def save_outcome(c: AsyncConnection, lid: int, o: dict[str, Any]) -> None:
    """``o`` holds already-typed values for OUTCOME_FIELDS (missing = NULL)."""
    if o.get("decision") not in OUTCOME_DECISIONS:
        raise ValueError(f"decision must be one of {', '.join(OUTCOME_DECISIONS)}")
    vals = [o.get(k) for k in OUTCOME_FIELDS]
    updates = ", ".join(f"{k}=EXCLUDED.{k}" for k in OUTCOME_FIELDS)
    await c.execute(
        f"""INSERT INTO outcomes (listing_id, {', '.join(OUTCOME_FIELDS)}) VALUES (%s{', %s' * len(OUTCOME_FIELDS)})
            ON CONFLICT (listing_id) DO UPDATE SET {updates}, updated_at=now()""", (lid, *vals))


# ---- settings and channels ---------------------------------------------------

async def save_settings(c: AsyncConnection, key: str, value: dict[str, Any]) -> None:
    if key not in DEFAULTS:
        raise KeyError(key)
    await save_section(c, key, value)
    await db.notify_config_changed(c, f"settings:{key}")


async def reset_settings(c: AsyncConnection, key: str) -> None:
    await c.execute("DELETE FROM settings WHERE key = %s", (key,))
    await db.notify_config_changed(c, f"settings:{key}")


async def save_channel(c: AsyncConnection, cid: int | None, name: str, url: str | None, enabled: bool) -> int | None:
    """Create, or update ``cid``. A None ``url`` on update keeps the stored one."""
    if cid:
        cur = await c.execute("UPDATE notification_channels SET name=%s, url=COALESCE(%s, url), enabled=%s WHERE id=%s RETURNING id",
                              (name, url, enabled, cid))
        row = await cur.fetchone()
        return row["id"] if row else None
    if not url:
        raise ValueError("url is required")
    cur = await c.execute("INSERT INTO notification_channels (name, url, enabled) VALUES (%s,%s,%s) RETURNING id",
                          (name, url, enabled))
    return (await cur.fetchone())["id"]


async def delete_channel(c: AsyncConnection, cid: int) -> bool:
    cur = await c.execute("DELETE FROM notification_channels WHERE id = %s RETURNING id", (cid,))
    return await cur.fetchone() is not None
