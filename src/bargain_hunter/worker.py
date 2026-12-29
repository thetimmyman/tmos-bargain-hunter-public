"""Long-running worker: polls due searches, retries alerts, runs the optional
model review and housekeeping. Configuration is re-read from the database on
every cycle, and LISTEN/NOTIFY wakes the loop as soon as the UI saves."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from bargain_hunter import db, llm, repo
from bargain_hunter.engine import Engine
from bargain_hunter.evaluators.base import SearchSpec
from bargain_hunter.models import Listing
from bargain_hunter.notify import Notifier, claim, compose
from bargain_hunter.scheduler import SearchCadence, budget_scale, next_interval, pace_factor
from bargain_hunter.settings import Settings
from bargain_hunter.sources.base import Source, SourceError

log = logging.getLogger(__name__)
UTC = timezone.utc


def _day_fraction(now: datetime) -> float:
    local = now.astimezone(repo.QUOTA_TZ)
    return (local.hour * 3600 + local.minute * 60 + local.second) / 86400


def _next_quota_reset(now: datetime) -> datetime:
    local = now.astimezone(repo.QUOTA_TZ)
    tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return tomorrow.astimezone(UTC)


class Worker:
    def __init__(self, pool: AsyncConnectionPool, sources: dict[str, Source], notifier: Notifier | None = None):
        self.pool = pool
        self.sources = sources
        self.notifier = notifier or Notifier()
        self.engine = Engine(pool, sources, self.notifier)
        self.settings = Settings()
        self.stop = asyncio.Event()
        self.wake = asyncio.Event()

    # ---- polling --------------------------------------------------------------
    async def _due_searches(self, conn: AsyncConnection) -> list[dict[str, Any]]:
        # Expiry and match-count pauses are applied here, so they hold across restarts.
        await conn.execute(
            "UPDATE saved_searches SET enabled=false, paused_reason='expired' WHERE enabled AND expires_at <= now()")
        await conn.execute(
            """UPDATE saved_searches s SET enabled=false, paused_reason='reached ' || s.pause_after_matches || ' matches'
               WHERE enabled AND pause_after_matches IS NOT NULL AND
                 (SELECT count(*) FROM search_matches m WHERE m.search_id=s.id AND m.decision='match') >= s.pause_after_matches""")
        cur = await conn.execute(
            "SELECT * FROM saved_searches WHERE enabled AND next_run_at <= now() ORDER BY priority, next_run_at LIMIT 10")
        return list(await cur.fetchall())

    async def _cadences(self, conn: AsyncConnection) -> list[SearchCadence]:
        cur = await conn.execute(
            """SELECT s.id, s.poll_interval_s, s.priority, s.consecutive_errors,
                 (SELECT count(*) FROM (SELECT new_items FROM poll_runs r WHERE r.search_id=s.id AND r.error IS NULL
                    ORDER BY started_at DESC LIMIT 12) q WHERE q.new_items = 0) AS quiet_runs
               FROM saved_searches s WHERE s.enabled""")
        return [SearchCadence(**r) for r in await cur.fetchall()]

    async def _source_paused(self, conn: AsyncConnection, source: str) -> bool:
        cur = await conn.execute("SELECT paused_until FROM source_state WHERE source=%s", (source,))
        r = await cur.fetchone()
        return bool(r and r["paused_until"] and r["paused_until"] > datetime.now(UTC))

    async def poll_once(self) -> int:
        """Poll every due search once. Returns the number polled."""
        async with self.pool.connection() as conn:
            settings = await self.settings.load(conn)
            due = await self._due_searches(conn)
            if not due:
                return 0
            cadences = {c.id: c for c in await self._cadences(conn)}
        pol = settings["polling"]
        budget = float(pol["daily_budget"])
        search_budget = budget * (1 - pol["detail_reserve_pct"] / 100)
        polled = 0
        for row in due:
            if self.stop.is_set():
                break
            search = SearchSpec.from_row(row)
            source = self.sources.get(search.source)
            async with self.pool.connection() as conn:
                if source is None or not source.configured():
                    await conn.execute(
                        "UPDATE saved_searches SET last_error=%s, next_run_at=now() + interval '10 minutes' WHERE id=%s",
                        (f"source '{search.source}' is not configured", search.id))
                    continue
                if await self._source_paused(conn, search.source):
                    continue
                used = await repo.calls_today(conn, source.name)
            now = datetime.now(UTC)
            if used >= budget:
                async with self.pool.connection() as conn:
                    await conn.execute("UPDATE saved_searches SET next_run_at=%s, last_error=%s WHERE id=%s",
                                       (_next_quota_reset(now), "daily API budget used up", search.id))
                continue
            remaining_detail = max(0, int(budget - used) - 1)
            detail_budget = min(int(pol["detail_fetch_per_poll"]), remaining_detail)
            error: str | None = None
            result = None
            run_id = None
            async with self.pool.connection() as conn:
                cur = await conn.execute("INSERT INTO poll_runs (search_id) VALUES (%s) RETURNING id", (search.id,))
                run_id = (await cur.fetchone())["id"]
            try:
                result = await self.engine.poll(search, settings, detail_budget=detail_budget)
            except SourceError as e:
                error = str(e)
                if e.retry_after:
                    async with self.pool.connection() as conn:
                        await conn.execute(
                            """INSERT INTO source_state (source, paused_until, last_error) VALUES (%s, now() + %s * interval '1 second', %s)
                               ON CONFLICT (source) DO UPDATE SET paused_until=EXCLUDED.paused_until, last_error=EXCLUDED.last_error,
                               updated_at=now()""", (search.source, e.retry_after, error))
            except Exception as e:  # noqa: BLE001 - one bad poll must not kill the loop
                log.exception("poll of search %s failed", search.id)
                error = f"{type(e).__name__}: {e}"[:300]
            polled += 1
            async with self.pool.connection() as conn:
                c = cadences.get(search.id) or SearchCadence(search.id, search.poll_interval_s, search.priority)
                c.consecutive_errors = (row["consecutive_errors"] + 1) if error else 0
                if result is not None:
                    c.quiet_runs = c.quiet_runs + 1 if result.new_items == 0 else 0
                used = await repo.calls_today(conn, search.source)
                scale = budget_scale(list(cadences.values()), search_budget).get(search.id, 1.0)
                pace = pace_factor(used, search_budget, _day_fraction(now))
                if pace == float("inf"):
                    next_at = _next_quota_reset(now)
                else:
                    secs = next_interval(c, scale=scale, pace=pace, adaptive=bool(pol["adaptive"]),
                                         backoff_max_s=int(pol["backoff_max_s"]))
                    next_at = datetime.now(UTC) + timedelta(seconds=secs)
                await conn.execute(
                    """UPDATE saved_searches SET last_run_at=now(), next_run_at=%s,
                         last_success_at=CASE WHEN %s::text IS NULL THEN now() ELSE last_success_at END,
                         last_error=%s, consecutive_errors=%s WHERE id=%s""",
                    (next_at, error, error, c.consecutive_errors, search.id))
                if result is not None:
                    await conn.execute(
                        """UPDATE poll_runs SET finished_at=now(), api_calls=%s, items_seen=%s, new_items=%s, changed_items=%s,
                             matches=%s, reviews=%s, rejects=%s WHERE id=%s""",
                        (result.api_calls, result.items_seen, result.new_items, result.changed_items, result.matches,
                         result.reviews, result.rejects, run_id))
                else:
                    await conn.execute("UPDATE poll_runs SET finished_at=now(), error=%s WHERE id=%s", (error, run_id))
        return polled

    async def _sleep_until_next(self) -> None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT GREATEST(1, LEAST(60, EXTRACT(EPOCH FROM min(next_run_at) - now()))) AS s"
                " FROM saved_searches WHERE enabled")
            r = await cur.fetchone()
        delay = float(r["s"]) if r and r["s"] is not None else 30.0
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=delay)
        except TimeoutError:
            pass

    async def poll_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.poll_once()
                async with self.pool.connection() as conn:
                    await repo.heartbeat(conn, "poller")
            except Exception:  # noqa: BLE001
                log.exception("poll loop iteration failed")
                await asyncio.sleep(10)
            await self._sleep_until_next()

    async def listen_loop(self) -> None:
        """Wake the poller immediately when the UI changes configuration."""
        while not self.stop.is_set():
            try:
                conn = await AsyncConnection.connect(db.database_url(), autocommit=True)
                async with conn:
                    await conn.execute(f"LISTEN {db.CONFIG_CHANNEL}")
                    async for _ in conn.notifies():
                        self.settings.invalidate()
                        self.wake.set()
                        if self.stop.is_set():
                            break
            except Exception:  # noqa: BLE001
                log.warning("config listener dropped; reconnecting")
                await asyncio.sleep(5)

    # ---- alert retries --------------------------------------------------------
    async def retry_once(self) -> int:
        """Deliver due pending notifications once. Returns the number completed."""
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id FROM notifications WHERE status='pending' AND attempts < 5"
                " AND created_at < now() - interval '20 seconds' ORDER BY id LIMIT 20")
            ids = [r["id"] for r in await cur.fetchall()]
        processed = 0
        for nid in ids:
            if self.stop.is_set():
                break
            try:
                async with self.pool.connection() as conn:
                    await self.notifier.deliver(conn, nid)
                processed += 1
            except Exception:  # noqa: BLE001 - one bad row must not block later pending alerts
                log.exception("notification %s retry failed", nid)
        return processed

    async def retry_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.retry_once()
            except Exception:  # noqa: BLE001
                log.exception("notification retry failed")
            await self._sleep(30)

    # ---- model review ---------------------------------------------------------
    async def analyse_once(self) -> bool:
        async with self.pool.connection() as conn:
            settings = await self.settings.load(conn)
            cfg = settings["llm"]
            if not cfg["enabled"]:
                return False
            cur = await conn.execute(
                "SELECT count(*) AS n FROM listing_analysis WHERE finished_at > now() - interval '1 hour'")
            if (await cur.fetchone())["n"] >= cfg["max_per_hour"]:
                return False
            # One worker process, one model request at a time: no claim needed.
            cur = await conn.execute("SELECT * FROM listing_analysis WHERE status='pending' ORDER BY id LIMIT 1")
            job = await cur.fetchone()
            if not job:
                return False
            cur = await conn.execute(
                """SELECT l.*, m.evaluation, m.tier, s.name AS search_name, s.notify_channel_ids, s.id AS sid
                   FROM listings l JOIN search_matches m ON m.listing_id = l.id AND m.search_id = %s
                   JOIN saved_searches s ON s.id = m.search_id WHERE l.id = %s""",
                (job["search_id"], job["listing_id"]))
            row = await cur.fetchone()
        if not row:
            async with self.pool.connection() as conn:
                await conn.execute("UPDATE listing_analysis SET status='skipped', finished_at=now() WHERE id=%s", (job["id"],))
            return True
        listing = dict(row)
        listing["delivered"] = float((row["current_bid"] or row["price"] or 0) + (row["shipping_cost"] or 0))
        try:
            result = await llm.analyse(cfg, listing, row["evaluation"])
            status, err = "done", None
        except Exception as e:  # noqa: BLE001
            result, status, err = None, "failed", f"{type(e).__name__}: {str(e)[:200]}"
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE listing_analysis SET status=%s, result=%s::jsonb, error=%s, model=%s, finished_at=now() WHERE id=%s",
                (status, json.dumps(result) if result else None, err, cfg["model"], job["id"]))
            if result and settings["notify"]["update_on_analysis"]:
                await self._analysis_update(conn, row, result, settings)
        return True

    async def _analysis_update(self, conn: AsyncConnection, row: dict[str, Any], result: dict[str, Any],
                               settings: dict[str, Any]) -> None:
        """Follow-up alert only when the model contradicts the alert that went out:
        it rates the board materially below what the deterministic pass claimed.
        Concerns on their own are not news: across the 24 real listings sampled in
        2026-10 the model found something to worry about on all 24, most of it
        restating the condition the alert already quoted."""
        concerns = result.get("concerns") or []
        p = result.get("board_functional_probability")
        det = llm.deterministic_probability(row["evaluation"])
        if p is None or det is None or p > det - 0.15:
            return
        cur = await conn.execute("SELECT count(*) AS n FROM notifications WHERE listing_id=%s AND kind='update'", (row["id"],))
        if (await cur.fetchone())["n"] >= settings["notify"]["max_update_per_listing"]:
            return
        cur = await conn.execute("SELECT 1 FROM notifications WHERE listing_id=%s AND kind='initial'", (row["id"],))
        if not await cur.fetchone():
            return
        listing = _listing_from_row(row)
        note = "AI review (heuristic): " + (f"board works ~{p:.0%}; " if p is not None else "") + "; ".join(concerns[:3])
        msg = compose(listing, row["evaluation"], kind="update", search_names=[row["search_name"]], note=note)
        nid = await claim(conn, dedupe_key=f"l{row['id']}:ai:{row['revision']}", search_id=row["sid"], listing_id=row["id"],
                          kind="update", msg=msg, channel_ids=list(row["notify_channel_ids"]))
        if nid and row["notify_channel_ids"]:
            await self.notifier.deliver(conn, nid)

    async def analysis_loop(self) -> None:
        while not self.stop.is_set():
            worked = False
            try:
                worked = await self.analyse_once()
            except Exception:  # noqa: BLE001
                log.exception("analysis failed")
            await self._sleep(2 if worked else 30)

    # ---- housekeeping ---------------------------------------------------------
    async def maintenance_once(self) -> None:
        async with self.pool.connection() as conn:
            settings = await self.settings.load(conn)
            ret = settings["retention"]
            # eBay content that is no longer public is deleted; what the user
            # recorded (watchlist, outcomes) is kept.
            await conn.execute(
                """DELETE FROM listings l WHERE l.status <> 'active' AND l.last_seen_at < now() - %s * interval '1 day'
                   AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.listing_id = l.id)
                   AND NOT EXISTS (SELECT 1 FROM watchlist w WHERE w.listing_id = l.id)""", (ret["ended_listing_days"],))
            await conn.execute(
                """DELETE FROM listings l WHERE l.last_seen_at < now() - %s * interval '1 day'
                   AND NOT EXISTS (SELECT 1 FROM search_matches m WHERE m.listing_id = l.id AND m.decision <> 'reject')
                   AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.listing_id = l.id)
                   AND NOT EXISTS (SELECT 1 FROM watchlist w WHERE w.listing_id = l.id)""", (ret["rejected_listing_days"],))
            # Ended listings kept for the user's own record (watchlist, outcome)
            # keep only what that record needs; the eBay content goes.
            await conn.execute(
                """UPDATE listings SET description=NULL, condition_description=NULL, aspects='{}', image_urls='{}',
                     image_url=NULL, raw=NULL, seller_username=NULL
                   WHERE status <> 'active' AND last_seen_at < now() - %s * interval '1 day'
                     AND (description IS NOT NULL OR raw IS NOT NULL OR image_url IS NOT NULL)""", (ret["ended_listing_days"],))
            # A listing unseen for 2 days and past its end date has ended.
            await conn.execute(
                """UPDATE listings SET status='ended' WHERE status='active'
                   AND (item_end_at < now() OR last_seen_at < now() - interval '2 days')""")
            await conn.execute("UPDATE listings SET raw=NULL WHERE raw IS NOT NULL AND first_seen_at < now() - %s * interval '1 hour'",
                               (ret["raw_json_hours"],))
            await conn.execute("DELETE FROM poll_runs WHERE started_at < now() - %s * interval '1 day'", (ret["poll_runs_days"],))
            await repo.heartbeat(conn, "maintenance")

    async def refresh_watchlist_once(self) -> int:
        """Re-read watched listings (one getItem each) for price and availability."""
        async with self.pool.connection() as conn:
            settings = await self.settings.load(conn)
            mins = settings["polling"]["watchlist_refresh_minutes"]
            cur = await conn.execute(
                """SELECT w.listing_id, l.source, l.source_item_id FROM watchlist w JOIN listings l ON l.id = w.listing_id
                   WHERE l.status='active' AND (w.last_refreshed_at IS NULL OR w.last_refreshed_at < now() - %s * interval '1 minute')
                   LIMIT 10""", (mins,))
            rows = await cur.fetchall()
            budget = settings["polling"]["daily_budget"]
        n = 0
        for r in rows:
            src = self.sources.get(r["source"])
            if not src or not src.configured():
                continue
            async with self.pool.connection() as conn:
                if await repo.calls_today(conn, r["source"]) >= budget:
                    return n
            try:
                fresh, calls = await src.refresh(r["source_item_id"])
            except SourceError:
                continue
            n += 1
            async with self.pool.connection() as conn:
                await repo.add_api_calls(conn, r["source"], calls)
                if fresh is None:
                    await conn.execute("UPDATE listings SET status='ended' WHERE id=%s", (r["listing_id"],))
                else:
                    async with conn.transaction():
                        up = await repo.upsert_listing(conn, fresh, store_seller=settings["privacy"]["store_seller_ids"])
                    if up.price_change is not None and up.price_change < 0:
                        await self._watch_drop_alert(conn, up.id, fresh, up.price_change)
                await conn.execute("UPDATE watchlist SET last_refreshed_at=now() WHERE listing_id=%s", (r["listing_id"],))
        return n

    async def _watch_drop_alert(self, conn: AsyncConnection, listing_id: int, fresh: Listing, change: Decimal) -> None:
        """A watched listing got cheaper: alert through its best-scoring search,
        if the drop clears that search's threshold."""
        cur = await conn.execute(
            """SELECT m.evaluation, s.id, s.name, s.notify_channel_ids, s.price_drop_alert_pct FROM search_matches m
               JOIN saved_searches s ON s.id = m.search_id WHERE m.listing_id = %s AND m.decision <> 'reject'
               ORDER BY m.score DESC NULLS LAST LIMIT 1""", (listing_id,))
        m = await cur.fetchone()
        new = fresh.delivered_price
        if not m or new is None or new - change <= 0 or (-change / (new - change) * 100) < m["price_drop_alert_pct"]:
            return
        msg = compose(fresh, m["evaluation"], kind="price_drop", search_names=[m["name"]], note="On your watchlist.")
        nid = await claim(conn, dedupe_key=f"l{listing_id}:drop:{new}", search_id=m["id"], listing_id=listing_id,
                          kind="price_drop", msg=msg, channel_ids=list(m["notify_channel_ids"]))
        if nid and m["notify_channel_ids"]:
            await self.notifier.deliver(conn, nid)

    async def maintenance_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.maintenance_once()
                await self.refresh_watchlist_once()
            except Exception:  # noqa: BLE001
                log.exception("maintenance failed")
            await self._sleep(600)

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=s)
        except TimeoutError:
            pass

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._request_stop)
        tasks = [asyncio.create_task(t()) for t in (self.poll_loop, self.listen_loop, self.retry_loop,
                                                     self.analysis_loop, self.maintenance_loop)]
        await self.stop.wait()
        log.info("shutting down: letting the current poll finish")
        self.wake.set()
        tasks[1].cancel()  # the listener only waits for notifications; nothing to finish
        done, pending = await asyncio.wait(tasks, timeout=30)
        for t in pending:
            t.cancel()
        await self.notifier.aclose()

    def _request_stop(self) -> None:
        self.stop.set()
        self.wake.set()


def _listing_from_row(r: dict[str, Any]) -> Listing:
    return Listing(
        source=r["source"], source_item_id=r["source_item_id"], title=r["title"], url=r["url"], price=r["price"],
        currency=r["currency"], shipping_cost=r["shipping_cost"], shipping_known=r["shipping_known"],
        buying_options=list(r["buying_options"] or []), current_bid=r["current_bid"], bid_count=r["bid_count"],
        condition=r["condition"], condition_id=r["condition_id"], condition_description=r["condition_description"],
        description=r["description"], aspects=r["aspects"] or {}, image_url=r["image_url"],
        image_urls=list(r["image_urls"] or []), seller_feedback_pct=r["seller_feedback_pct"],
        seller_feedback_score=r["seller_feedback_score"], location_country=r["location_country"],
        item_created_at=r["item_created_at"], item_end_at=r["item_end_at"],
        details_fetched=r["details_fetched_at"] is not None,
    )
