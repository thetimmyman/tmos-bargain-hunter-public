"""The discovery pipeline for one saved search.

search (1 call) -> upsert + dedupe -> generic filters -> evaluator.quick ->
detail fetch for survivors (budgeted) -> full evaluation + score ->
notification claim + immediate delivery -> optional LLM analysis queue.

Cheap deterministic checks run first; nothing here calls a model.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import ROUND_UP, Decimal
from typing import Any

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from bargain_hunter import evaluators, repo
from bargain_hunter.evaluators.base import SearchSpec, generic_filter
from bargain_hunter.models import TIER_RANK, Evaluation, Listing
from bargain_hunter.notify import Notifier, claim, compose, passes_threshold
from bargain_hunter.scoring import combine
from bargain_hunter.sources.base import SearchQuery, Source

log = logging.getLogger(__name__)


@dataclass
class PollResult:
    api_calls: int = 0
    items_seen: int = 0
    new_items: int = 0
    changed_items: int = 0
    matches: int = 0
    reviews: int = 0
    rejects: int = 0
    notified: list[int] = field(default_factory=list)


def build_query(search: SearchSpec) -> SearchQuery:
    cap = None
    if search.max_delivered_price is not None:
        # Upwards to cents so the query never drops a listing the local cap
        # would still accept (see generic_filter).
        raised = (search.max_delivered_price * (1 + search.best_offer_headroom)).quantize(
            Decimal("0.01"), rounding=ROUND_UP)
        cap = float(raised)
    return SearchQuery(
        keywords=search.keywords,
        category_ids=search.category_ids[:1],
        listing_types=search.listing_types,
        condition_ids=search.condition_ids,
        max_price=cap,
        item_location_country=search.item_location_country,
        limit=100,
        extra={"delivery_country": search.item_location_country} if search.item_location_country else {},
    )


@dataclass
class _Candidate:
    listing: Listing
    up: repo.Upserted
    ev: Evaluation | None = None


class Engine:
    def __init__(self, pool: AsyncConnectionPool, sources: dict[str, Source], notifier: Notifier):
        self.pool = pool
        self.sources = sources
        self.notifier = notifier

    async def poll(self, search: SearchSpec, settings: dict[str, Any], *, detail_budget: int) -> PollResult:
        source = self.sources[search.source]
        evaluator = evaluators.get(search.evaluator)
        res = PollResult()
        page = await source.search(build_query(search))
        res.api_calls += page.calls
        res.items_seen = len(page.listings)
        store_seller = bool(settings["privacy"]["store_seller_ids"])

        todo: list[_Candidate] = []
        async with self.pool.connection() as conn:
            await repo.add_api_calls(conn, source.name, page.calls)
            for listing in page.listings:
                async with conn.transaction():
                    up = await repo.upsert_listing(conn, listing, store_seller=store_seller,
                                                   keep_raw=settings["retention"]["raw_json_hours"] > 0)
                res.new_items += up.is_new
                res.changed_items += bool(up.price_change)
                state = await repo.match_state(conn, search.id, up.id)
                if state is not None and state["evaluated_revision"] >= up.revision:
                    continue  # already evaluated this exact revision for this search
                if not up.is_new:
                    await repo.hydrate_details(conn, up.id, listing)
                todo.append(_Candidate(listing, up))

            # Stage 1: deterministic, summary-only filters.
            survivors: list[_Candidate] = []
            for c in todo:
                reason = generic_filter(c.listing, search)
                ev = Evaluation(decision="reject", reject_reason=reason) if reason else evaluator.quick(c.listing, search, settings)
                if ev is not None:
                    c.ev = combine(ev, settings, delivered=None)
                    await repo.record_evaluation(conn, search.id, c.up.id, c.up.revision, c.ev)
                    res.rejects += 1
                else:
                    survivors.append(c)

        # Stage 2: detail fetch, cheapest first, within this poll's allowance.
        need = [c for c in survivors if evaluator.wants_details(c.listing, search)]
        need.sort(key=lambda c: c.listing.delivered_price or Decimal("1e9"))
        fetch = need[:max(detail_budget, 0)]
        if fetch:
            enriched, calls = await source.get_details([c.listing for c in fetch])
            res.api_calls += calls
            by_id = {l.source_item_id: l for l in enriched}
            gone = {c.listing.source_item_id for c in fetch} - set(by_id)
            async with self.pool.connection() as conn:
                await repo.add_api_calls(conn, source.name, calls)
                for c in fetch:
                    if c.listing.source_item_id in gone:
                        await conn.execute("UPDATE listings SET status='ended' WHERE id=%s", (c.up.id,))
                        continue
                    c.listing = by_id[c.listing.source_item_id]
                    async with conn.transaction():
                        c.up = await repo.upsert_listing(conn, c.listing, store_seller=store_seller)
            survivors = [c for c in survivors if c.listing.source_item_id not in gone]

        # Stage 3: full evaluation, record, alert.
        async with self.pool.connection() as conn:
            for c in survivors:
                previous = await repo.match_state(conn, search.id, c.up.id)
                ev = evaluator.evaluate(c.listing, search, settings)
                if not c.listing.details_fetched and evaluator.wants_details(c.listing, search):
                    ev.flags.append("details not fetched yet (API budget)")
                c.ev = ev
                await repo.record_evaluation(conn, search.id, c.up.id, c.up.revision, ev)
                res.matches += ev.decision == "match"
                res.reviews += ev.decision == "review"
                res.rejects += ev.decision == "reject"
                nid = await self._maybe_notify(conn, search, c, ev, previous)
                if nid:
                    res.notified.append(nid)
                await self._maybe_queue_analysis(conn, search, c, ev, settings)
        return res

    async def _maybe_notify(self, conn: AsyncConnection, search: SearchSpec, c: _Candidate, ev: Evaluation,
                            previous: dict[str, Any] | None) -> int | None:
        if not passes_threshold(ev, search.notify_min_tier, search.notify_min_score):
            return None
        cur = await conn.execute("SELECT 1 FROM hidden_listings WHERE listing_id = %s", (c.up.id,))
        if await cur.fetchone():
            return None  # hidden by hand: no alerts, not even a price drop
        names = [search.name]
        # Deduplicate per listing, across searches: one initial alert, then
        # price drops beyond the search's threshold.
        cur = await conn.execute(
            "SELECT 1 FROM notifications WHERE listing_id=%s AND kind IN ('initial','price_drop') LIMIT 1", (c.up.id,))
        already = await cur.fetchone() is not None
        if not already:
            key, kind = f"l{c.up.id}:initial", "initial"
        else:
            drop = c.up.price_change
            old = (c.listing.delivered_price or Decimal(0)) - (drop or Decimal(0))
            if not drop or drop >= 0 or old <= 0 or (-drop / old * 100) < search.price_drop_alert_pct:
                upgraded = previous and previous["tier"] and TIER_RANK[ev.tier] > TIER_RANK.get(previous["tier"], 0)
                if not upgraded:
                    return None
                key, kind = f"l{c.up.id}:tier:{ev.tier}", "update"
            else:
                key, kind = f"l{c.up.id}:drop:{c.listing.delivered_price}", "price_drop"
        msg = compose(c.listing, ev, kind=kind, search_names=names)
        nid = await claim(conn, dedupe_key=key, search_id=search.id, listing_id=c.up.id, kind=kind, msg=msg,
                          channel_ids=list(search.notify_channel_ids))
        if nid and search.notify_channel_ids:
            await self.notifier.deliver(conn, nid)
        return nid

    async def _maybe_queue_analysis(self, conn: AsyncConnection, search: SearchSpec, c: _Candidate, ev: Evaluation,
                                    settings: dict[str, Any]) -> None:
        llm = settings["llm"]
        if not llm["enabled"] or ev.decision == "reject" or not ev.tier:
            return
        if TIER_RANK[ev.tier] < TIER_RANK.get(llm["min_tier"], 1):
            return
        await conn.execute(
            "INSERT INTO listing_analysis (listing_id, search_id, kind, input_revision) VALUES (%s,%s,'llm_text',%s)"
            " ON CONFLICT DO NOTHING",
            (c.up.id, search.id, c.up.revision),
        )
