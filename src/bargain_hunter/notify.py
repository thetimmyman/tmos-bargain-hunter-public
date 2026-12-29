"""Alert composition, de-duplication and delivery.

Delivery is claim-then-send: the notification row (unique dedupe_key) is
inserted first, so a crash or restart can never produce a second alert for the
same key. Channels are Apprise URLs; ``ntfy+http(s)://host/topic`` is sent
natively so the alert carries a tap-to-open link and a priority.
"""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit
import os
from dataclasses import dataclass
from typing import Any

import apprise
import httpx
from psycopg import AsyncConnection

from bargain_hunter.models import TIER_RANK, Evaluation, Listing

log = logging.getLogger(__name__)

TIER_TITLE = {"exceptional": "EXCEPTIONAL DEAL", "strong": "DEAL FOUND", "review": "REVIEW"}
NTFY_PRIORITY = {"exceptional": 5, "strong": 4, "review": 3}
NTFY_TAGS = {"exceptional": ["rotating_light", "moneybag"], "strong": ["moneybag"], "review": ["mag"]}


@dataclass
class Message:
    title: str
    body: str
    url: str
    tier: str | None


def _money(v: Any) -> str:
    return f"${float(v):,.2f}" if v is not None else "?"


def _finding(ev: dict[str, Any], key: str) -> dict[str, Any] | None:
    return next((f for f in ev.get("findings", []) if f["key"] == key), None)


def _prov(f: dict[str, Any] | None) -> str:
    if not f or f.get("value") in (None, ""):
        return "unknown"
    tag = {"verified": "verified", "seller": "seller", "inferred": "inferred"}.get(f["provenance"], f["provenance"])
    return f"{f['value']} ({tag})"


def compose(listing: Listing, ev: Evaluation | dict[str, Any], *, kind: str = "initial", search_names: list[str] | None = None,
            note: str = "") -> Message:
    e = ev.to_json() if isinstance(ev, Evaluation) else ev
    tier = e.get("tier")
    head = e.get("headline") or listing.title
    prefix = {"initial": TIER_TITLE.get(tier or "", "DEAL"), "update": "UPDATED", "price_drop": "PRICE DROP"}.get(kind, "DEAL")
    title = f"{prefix} — {head}"[:180]
    lines = []
    ask = listing.ask_price
    ship = "shipping ?" if not listing.shipping_known else f"{_money(listing.shipping_cost)} ship"
    kind_label = "Auction" if listing.is_auction else ("Best Offer" if "BEST_OFFER" in listing.buying_options else "Buy It Now")
    lines.append(f"{_money(listing.delivered_price)} delivered ({_money(ask)} + {ship}) · {kind_label}")
    cpu, cores = _finding(e, "cpu_sku"), _finding(e, "cpu_cores")
    if cpu or cores:
        lines.append(f"CPU: {_prov(cpu)} · {_prov(cores)}")
    slots, ram = _finding(e, "ram_slots"), _finding(e, "ram_max")
    if slots or ram:
        lines.append(f"RAM: {_prov(slots)} slots, max {_prov(ram)}")
    defects = [f for f in e.get("findings", []) if f["key"].startswith("defect_")]
    if any(f["key"] == "defect_missing_ssd" for f in defects):
        lines.append("SSD: not included")
    if defects:
        lines.append("Seller-reported: " + ", ".join(f["label"].lower() for f in defects[:6]))
    func = _finding(e, "functionality")
    risk = list(e.get("risks", [])) + [x for x in e.get("flags", []) if x]
    if func:
        risk.insert(0, f"functionality {func['value']}")
    if risk:
        lines.append("Risk: " + "; ".join(risk[:4]))
    if e.get("score") is not None:
        mo = e.get("max_offer")
        lines.append(f"Score {e['score']}/100" + (f" · max offer {_money(mo)} delivered" if mo is not None else ""))
    if listing.is_auction and listing.item_end_at:
        lines.append(f"Auction ends {listing.item_end_at:%a %H:%M} UTC · {listing.bid_count or 0} bids")
    if note:
        lines.append(note)
    if search_names:
        lines.append("Search: " + ", ".join(search_names))
    lines.append(listing.url)
    return Message(title=title, body="\n".join(lines), url=listing.url, tier=tier)


def resolve_url(url: str) -> str:
    if url.startswith("env:"):
        return os.environ.get(url[4:], "")
    return url


def passes_threshold(ev: Evaluation, min_tier: str, min_score: int) -> bool:
    if ev.decision == "reject" or not ev.tier or min_tier == "none":
        return False
    return TIER_RANK[ev.tier] >= TIER_RANK[min_tier] and (ev.score or 0) >= min_score


async def claim(conn: AsyncConnection, *, dedupe_key: str, search_id: int | None, listing_id: int | None, kind: str,
                msg: Message, channel_ids: list[int]) -> int | None:
    """Insert the notification row; None if this key was already claimed."""
    cur = await conn.execute(
        """INSERT INTO notifications (dedupe_key, search_id, listing_id, kind, tier, title, body, channel_ids, status)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (dedupe_key) DO NOTHING RETURNING id""",
        (dedupe_key, search_id, listing_id, kind, msg.tier, msg.title, msg.body, channel_ids,
         "pending" if channel_ids else "dashboard_only"),
    )
    row = await cur.fetchone()
    return row["id"] if row else None


class Notifier:
    def __init__(self, http: httpx.AsyncClient | None = None):
        self._http = http or httpx.AsyncClient(timeout=10.0)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send_one(self, url: str, msg: Message) -> None:
        if url.startswith(("ntfy+http://", "ntfy+https://")):
            # JSON publishing keeps UTF-8 titles intact (headers are ASCII-only).
            target = urlsplit(url.removeprefix("ntfy+"))
            payload = {
                "topic": target.path.strip("/"),
                "title": msg.title,
                "message": msg.body,
                "priority": NTFY_PRIORITY.get(msg.tier or "", 3),
                "tags": NTFY_TAGS.get(msg.tier or "", ["shopping_cart"]),
                "click": msg.url,
                "actions": [{"action": "view", "label": "Open listing", "url": msg.url}],
            }
            r = await self._http.post(f"{target.scheme}://{target.netloc}/", json=payload)
            r.raise_for_status()
            return
        ap = apprise.Apprise()
        if not ap.add(url):
            raise ValueError("unrecognised channel URL")
        ok = await asyncio.to_thread(ap.notify, title=msg.title, body=msg.body)
        if not ok:
            raise RuntimeError("apprise reported failure")

    async def deliver(self, conn: AsyncConnection, notification_id: int) -> str:
        cur = await conn.execute(
            """SELECT n.*, l.first_seen_at, l.url AS listing_url FROM notifications n
               LEFT JOIN listings l ON l.id = n.listing_id WHERE n.id = %s""",
            (notification_id,),
        )
        n = await cur.fetchone()
        if not n or n["status"] not in ("pending",):
            return n["status"] if n else "missing"
        cur = await conn.execute("SELECT id, name, url FROM notification_channels WHERE id = ANY(%s) AND enabled", (n["channel_ids"],))
        channels = await cur.fetchall()
        msg = Message(n["title"], n["body"], n["listing_url"] or "", n["tier"])
        errors = []
        for ch in channels:
            url = resolve_url(ch["url"])
            if not url:
                errors.append(f"{ch['name']}: URL not configured")
                continue
            try:
                await self._send_one(url, msg)
            except Exception as e:  # noqa: BLE001 - one bad channel must not block the rest
                log.warning("channel %s failed: %s", ch["name"], type(e).__name__)
                errors.append(f"{ch['name']}: {type(e).__name__}: {str(e)[:120]}")
        sent = len(channels) > len(errors)
        status = "sent" if sent else ("failed" if n["attempts"] >= 4 else "pending")
        await conn.execute(
            """UPDATE notifications SET status=%s, attempts=attempts+1, error=%s,
                 sent_at=CASE WHEN %s THEN now() END,
                 latency_ms=CASE WHEN %s AND %s::timestamptz IS NOT NULL
                   THEN (extract(epoch FROM now() - %s::timestamptz) * 1000)::bigint END
               WHERE id=%s""",
            (status, "; ".join(errors) or None, sent, sent, n["first_seen_at"], n["first_seen_at"], notification_id),
        )
        return status

    async def send_test(self, url: str) -> None:
        await self._send_one(resolve_url(url), Message("Bargain hunter test", "Test notification from the bargain hunter.",
                                                       "https://www.ebay.com/", "review"))
