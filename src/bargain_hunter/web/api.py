"""JSON API for the dashboard: the dashboard's reads and
controls, behind a bearer token (BH_API_TOKEN). Every change is written to the
append-only ``api_actions`` table with the caller's X-Actor. Channel URLs can
carry credentials, so they are write-only here: reads give the scheme only."""

from __future__ import annotations

import json
import logging
import os
import secrets
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from psycopg import errors

from bargain_hunter import evaluators, repo
from bargain_hunter.settings import DEFAULTS
from bargain_hunter.web import ops

log = logging.getLogger(__name__)
UTC = timezone.utc
TIERS = ("exceptional", "strong", "review", "none")
LISTING_TYPES = [("FIXED_PRICE", "Buy It Now"), ("BEST_OFFER", "Best Offer"), ("AUCTION", "Auction")]
CONDITIONS = [("1000", "New"), ("1500", "Open box"), ("2000", "Certified refurbished"), ("2500", "Seller refurbished"),
              ("3000", "Used"), ("7000", "For parts or not working")]
# Listing columns never sent: the raw source payload and seller identity.
_HIDDEN = {"raw", "seller_username"}
_ACTOR_MAX = 80


def _auth(request: Request) -> str:
    token = os.environ.get("BH_API_TOKEN", "")
    if not token:
        raise HTTPException(503, "API disabled: BH_API_TOKEN is not set")
    got = request.headers.get("authorization", "")
    if not got.startswith("Bearer ") or not secrets.compare_digest(got[7:].encode(), token.encode()):
        raise HTTPException(401, "bad or missing bearer token")
    return (request.headers.get("x-actor") or "api").strip()[:_ACTOR_MAX] or "api"


def _listing(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _HIDDEN}


def _feed_item(r: dict[str, Any]) -> dict[str, Any]:
    ev = r.get("evaluation") or {}
    return {
        "id": r["id"], "title": r["title"], "url": r["url"], "image_url": r.get("image_url"), "status": r["status"],
        "condition": r.get("condition"), "buying_options": r["buying_options"], "price": r["price"],
        "shipping_cost": r["shipping_cost"], "shipping_known": r["shipping_known"], "current_bid": r["current_bid"],
        "bid_count": r["bid_count"], "delivered": r["delivered"], "first_seen_at": r["first_seen_at"],
        "last_seen_at": r["last_seen_at"], "item_end_at": r["item_end_at"], "search_id": r["search_id"],
        "search_name": r["search_name"], "decision": r["decision"], "tier": r["tier"], "score": r["score"],
        "reject_reason": r["reject_reason"], "feedback": r["feedback"], "watched": r["watched"],
        "hidden": bool(r.get("hidden")),
        "headline": ev.get("headline") or None, "max_offer": ev.get("max_offer"), "expected_value": ev.get("expected_value"),
        "flags": ev.get("flags") or [], "risks": ev.get("risks") or [],
    }


def _channel(r: dict[str, Any]) -> dict[str, Any]:
    url = r["url"] or ""
    kind = "env" if url.startswith("env:") else (url.split("://", 1)[0] if "://" in url else "unknown")
    return {"id": r["id"], "name": r["name"], "enabled": r["enabled"], "kind": kind}


def _creds() -> dict[str, Any]:
    return {"ebay": bool(os.environ.get("EBAY_CLIENT_ID") and os.environ.get("EBAY_CLIENT_SECRET")),
            "ebay_env": os.environ.get("EBAY_ENVIRONMENT", "production"),
            "buyer_postal": bool(os.environ.get("EBAY_BUYER_POSTAL"))}


def _dec(v: Any, what: str) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        raise HTTPException(422, f"{what} must be a number") from None
    if not d.is_finite():
        raise HTTPException(422, f"{what} must be a number")
    return d


def _opt_int(v: Any, what: str) -> int | None:
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise HTTPException(422, f"{what} must be an integer")
    try:
        return int(v)
    except ValueError:
        raise HTTPException(422, f"{what} must be an integer") from None


def _opt_bool(v: Any, what: str) -> bool | None:
    if v is None or isinstance(v, bool):
        return v
    raise HTTPException(422, f"{what} must be true, false or null")


def _opt_text(v: Any, what: str, limit: int = 2000) -> str | None:
    if v in (None, ""):
        return None
    if not isinstance(v, str):
        raise HTTPException(422, f"{what} must be text")
    return v[:limit]


class _JsonForm:
    """A JSON search body seen through the form interface parse_search_form
    reads, so the API and the dashboard validate a search the same way."""

    _CSV = ("exclude_keywords", "category_ids", "seller_exclude")
    _LISTS = ("listing_types", "condition_ids", "notify_channel_ids")

    def __init__(self, body: dict[str, Any]):
        self.b = body

    def get(self, key: str, default: Any = None) -> Any:
        b = self.b
        if key == "enabled":
            return "on" if b.get("enabled", True) is True else ""
        if key == "use_json":
            return "1"
        if key == "requirements_json":
            return json.dumps(b.get("requirements") or {})
        v = b.get(key, default)
        if key in self._CSV and isinstance(v, list):
            return ", ".join(str(x) for x in v)
        return default if v is None else (v if isinstance(v, str) else str(v))

    def getlist(self, key: str) -> list[str]:
        v = self.b.get(key) or []
        if not isinstance(v, list):
            raise ValueError(f"{key} must be a list")
        return [str(x) for x in v]


def search_values(body: Any) -> dict[str, Any]:
    from bargain_hunter.web.app import parse_search_form

    if not isinstance(body, dict):
        raise HTTPException(422, "body must be a JSON object")
    ev = body.get("evaluator", "generic")
    if ev not in evaluators.REGISTRY:
        raise HTTPException(422, f"unknown evaluator {ev!r}")
    if not isinstance(body.get("requirements", {}), dict):
        raise HTTPException(422, "requirements must be an object")
    if body.get("notify_min_tier", "strong") not in TIERS:
        raise HTTPException(422, f"notify_min_tier must be one of {', '.join(TIERS)}")
    known_types = {t for t, _ in LISTING_TYPES}
    if not set(map(str, body.get("listing_types") or [])) <= known_types:
        raise HTTPException(422, f"listing_types must be within {', '.join(sorted(known_types))}")
    try:
        values = parse_search_form(_JsonForm(body))
        values["notify_channel_ids"] = [int(x) for x in values["notify_channel_ids"]]
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return values


def router(conn: Callable[[], Any], state: dict[str, Any]) -> APIRouter:
    r = APIRouter(prefix="/api/v1")

    async def audit(actor: str, action: str, target: str | None, detail: dict[str, Any], status: int = 200) -> None:
        async with conn() as c:
            await c.execute("INSERT INTO api_actions (actor, action, target, detail, status) VALUES (%s,%s,%s,%s::jsonb,%s)",
                            (actor, action, target, json.dumps(jsonable_encoder(detail)), status))

    async def body(request: Request) -> dict[str, Any]:
        try:
            b = await request.json()
        except ValueError:
            raise HTTPException(400, "body is not valid JSON") from None
        if not isinstance(b, dict):
            raise HTTPException(422, "body must be a JSON object")
        return b

    def ok(**data: Any) -> JSONResponse:
        return JSONResponse(jsonable_encoder({"ok": True, **data}))

    # ---- reads -----------------------------------------------------------------
    @r.get("/overview")
    async def overview(actor: str = Depends(_auth)):
        async with conn() as c:
            settings = await state["settings"].load(c)
            feed = await ops.feed_rows(c, limit=150)
            searches = await ops.searches_with_counts(c)
            cur = await c.execute(
                """SELECT search_id, count(*) FILTER (WHERE started_at > now() - interval '24 hours') AS runs_24h,
                     count(*) FILTER (WHERE error IS NOT NULL AND started_at > now() - interval '24 hours') AS errors_24h,
                     coalesce(sum(api_calls) FILTER (WHERE started_at > now() - interval '24 hours'), 0) AS calls_24h,
                     max(started_at) AS last_run_started_at
                   FROM poll_runs GROUP BY search_id""")
            runs = {x["search_id"]: x for x in await cur.fetchall()}
            watch = await ops.watchlist_rows(c)
            cur = await c.execute("SELECT name, at, extract(epoch FROM now() - at) AS age_s FROM heartbeats ORDER BY name")
            beats = await cur.fetchall()
            cur = await c.execute("SELECT source, paused_until, last_error, updated_at FROM source_state")
            sources = await cur.fetchall()
            cur = await c.execute("SELECT coalesce(sum(calls), 0) AS n FROM api_usage WHERE day = %s", (repo.quota_day(),))
            calls_today = (await cur.fetchone())["n"]
            cur = await c.execute(
                """SELECT count(*) FILTER (WHERE kind <> 'test' AND created_at > now() - interval '24 hours') AS alerts_24h,
                     count(*) FILTER (WHERE status = 'failed') AS alerts_failed,
                     count(*) FILTER (WHERE status = 'pending') AS alerts_pending,
                     count(*) FILTER (WHERE read_at IS NULL AND kind <> 'test') AS unread
                   FROM notifications""")
            alerts = await cur.fetchone()
            cur = await c.execute(
                """SELECT count(*) FILTER (WHERE decision = 'match') AS matches,
                     count(*) FILTER (WHERE decision = 'review') AS reviews,
                     count(*) FILTER (WHERE decision = 'reject') AS rejects
                   FROM search_matches WHERE first_matched_at > now() - interval '24 hours'""")
            found = await cur.fetchone()
        out_searches = []
        for s in searches:
            run = runs.get(s["id"], {})
            out_searches.append({
                "id": s["id"], "name": s["name"], "description": s["description"], "enabled": s["enabled"],
                "paused_reason": s["paused_reason"], "evaluator": s["evaluator"], "keywords": s["keywords"],
                "max_delivered_price": s["max_delivered_price"], "priority": s["priority"],
                "poll_interval_s": s["poll_interval_s"], "notify_min_tier": s["notify_min_tier"],
                "next_run_at": s["next_run_at"], "last_run_at": s["last_run_at"], "last_success_at": s["last_success_at"],
                "last_error": s["last_error"], "consecutive_errors": s["consecutive_errors"],
                "n_match": s["n_match"], "n_review": s["n_review"], "runs_24h": run.get("runs_24h", 0),
                "errors_24h": run.get("errors_24h", 0), "calls_24h": run.get("calls_24h", 0),
            })
        return JSONResponse(jsonable_encoder({
            "generated_at": datetime.now(UTC),
            "quota_day": repo.quota_day(),
            "budget": {"calls_today": calls_today, "daily_budget": settings["polling"]["daily_budget"]},
            "creds": _creds(),
            "heartbeats": beats,
            "sources": sources,
            "alerts": alerts,
            "found_24h": found,
            "searches": out_searches,
            "feed": [_feed_item(x) for x in feed],
            "watchlist": [{k: v for k, v in _listing(w).items() if k not in ("description", "aspects", "image_urls")}
                          for w in watch],
        }))

    @r.get("/feed")
    async def feed(show: str = "deals", tier: str = "", search: int = 0, limit: int = 150, actor: str = Depends(_auth)):
        async with conn() as c:
            rows = await ops.feed_rows(c, tier=tier, search=search, show=show, limit=max(1, min(limit, 500)))
        return JSONResponse(jsonable_encoder({"items": [_feed_item(x) for x in rows]}))

    @r.get("/listings/{lid}")
    async def listing(lid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            b = await ops.listing_bundle(c, lid)
        if not b:
            raise HTTPException(404, "no such listing")
        b["listing"] = _listing(b["listing"])
        return JSONResponse(jsonable_encoder(b))

    @r.get("/performance")
    async def performance(actor: str = Depends(_auth)):
        async with conn() as c:
            data = await ops.performance(c)
        return JSONResponse(jsonable_encoder(data))

    @r.get("/schema")
    async def schema(actor: str = Depends(_auth)):
        async with conn() as c:
            cur = await c.execute("SELECT * FROM notification_channels ORDER BY name")
            channels = [_channel(x) for x in await cur.fetchall()]
        return JSONResponse(jsonable_encoder({
            "evaluators": [{"name": e.name, "label": e.label, "fields": e.form_fields(), "defaults": e.default_requirements()}
                           for e in evaluators.REGISTRY.values()],
            "listing_types": [{"value": v, "label": label} for v, label in LISTING_TYPES],
            "conditions": [{"value": v, "label": label} for v, label in CONDITIONS],
            "tiers": list(TIERS),
            "channels": channels,
        }))

    @r.get("/searches/{sid}")
    async def search_get(sid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            cur = await c.execute("SELECT * FROM saved_searches WHERE id = %s", (sid,))
            s = await cur.fetchone()
        if not s:
            raise HTTPException(404, "no such search")
        return JSONResponse(jsonable_encoder(s))

    @r.get("/settings")
    async def settings_get(actor: str = Depends(_auth)):
        async with conn() as c:
            data = await state["settings"].load(c)
            cur = await c.execute("SELECT key, updated_at FROM settings")
            overridden = {x["key"]: x["updated_at"] for x in await cur.fetchall()}
            cur = await c.execute("SELECT * FROM notification_channels ORDER BY name")
            channels = [_channel(x) for x in await cur.fetchall()]
        return JSONResponse(jsonable_encoder({
            "sections": {k: data[k] for k in DEFAULTS}, "defaults": DEFAULTS, "overridden": overridden,
            "channels": channels, "creds": _creds(),
        }))

    @r.get("/actions")
    async def actions(limit: int = 50, actor: str = Depends(_auth)):
        async with conn() as c:
            cur = await c.execute("SELECT * FROM api_actions ORDER BY id DESC LIMIT %s", (max(1, min(limit, 500)),))
            rows = await cur.fetchall()
        return JSONResponse(jsonable_encoder({"items": rows}))

    # ---- saved searches ----------------------------------------------------------
    async def _save(values: dict[str, Any], sid: int | None) -> int | None:
        try:
            async with conn() as c:
                return await ops.save_search(c, values, sid)
        except errors.UniqueViolation:
            raise HTTPException(409, f"a search named {values['name']!r} already exists") from None
        except errors.CheckViolation as e:
            raise HTTPException(422, f"rejected by the database: {e.diag.constraint_name}") from None

    @r.post("/searches")
    async def search_create(request: Request, actor: str = Depends(_auth)):
        values = search_values(await body(request))
        sid = await _save(values, None)
        await audit(actor, "search.create", f"search:{sid}", {"name": values["name"]})
        return ok(id=sid)

    @r.put("/searches/{sid}")
    async def search_update(sid: int, request: Request, actor: str = Depends(_auth)):
        values = search_values(await body(request))
        if await _save(values, sid) is None:
            raise HTTPException(404, "no such search")
        await audit(actor, "search.update", f"search:{sid}", {"name": values["name"], "enabled": values["enabled"]})
        return ok(id=sid)

    @r.put("/searches/{sid}/enabled")
    async def search_enabled(sid: int, request: Request, actor: str = Depends(_auth)):
        b = await body(request)
        if not isinstance(b.get("enabled"), bool):
            raise HTTPException(422, "enabled must be true or false")
        async with conn() as c:
            found = await ops.set_search_enabled(c, sid, b["enabled"])
        if not found:
            raise HTTPException(404, "no such search")
        await audit(actor, "search.enable" if b["enabled"] else "search.disable", f"search:{sid}", {})
        return ok(id=sid, enabled=b["enabled"])

    @r.post("/searches/{sid}/run")
    async def search_run(sid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            found = await ops.run_search_now(c, sid)
        if not found:
            raise HTTPException(404, "no such search")
        await audit(actor, "search.run", f"search:{sid}", {})
        return ok(id=sid)

    @r.post("/searches/{sid}/clone")
    async def search_clone(sid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            new = await ops.clone_search(c, sid)
        if not new:
            raise HTTPException(404, "no such search")
        await audit(actor, "search.clone", f"search:{sid}", {"new_id": new})
        return ok(id=new)

    @r.delete("/searches/{sid}")
    async def search_delete(sid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            cur = await c.execute("SELECT name FROM saved_searches WHERE id = %s", (sid,))
            row = await cur.fetchone()
            if not row or not await ops.delete_search(c, sid):
                raise HTTPException(404, "no such search")
        await audit(actor, "search.delete", f"search:{sid}", {"name": row["name"]})
        return ok(id=sid)

    # ---- listings ----------------------------------------------------------------
    async def _need_listing(lid: int) -> None:
        async with conn() as c:
            if not await ops.listing_exists(c, lid):
                raise HTTPException(404, "no such listing")

    @r.put("/listings/{lid}/watch")
    async def watch(lid: int, request: Request, actor: str = Depends(_auth)):
        b = await body(request)
        on = _opt_bool(b.get("on", True), "on")
        note = _opt_text(b.get("note"), "note", 500) or ""
        target = _dec(b.get("target_price"), "target_price")
        await _need_listing(lid)
        async with conn() as c:
            await ops.set_watch(c, lid, on is not False, note, target)
        await audit(actor, "listing.watch" if on is not False else "listing.unwatch", f"listing:{lid}",
                    {"target_price": target} if on is not False else {})
        return ok(id=lid)

    @r.put("/listings/{lid}/hidden")
    async def hide(lid: int, request: Request, actor: str = Depends(_auth)):
        hidden = (await body(request)).get("hidden")
        if not isinstance(hidden, bool):
            raise HTTPException(422, "hidden must be true or false")
        await _need_listing(lid)
        async with conn() as c:
            await ops.set_hidden(c, lid, hidden)
        await audit(actor, "listing.hide" if hidden else "listing.unhide", f"listing:{lid}", {})
        return ok(id=lid)

    @r.put("/listings/{lid}/feedback")
    async def feedback(lid: int, request: Request, actor: str = Depends(_auth)):
        b = await body(request)
        sid = _opt_int(b.get("search_id"), "search_id")
        value = b.get("value")
        if sid is None:
            raise HTTPException(422, "search_id is required")
        if value is not None and value not in ops.FEEDBACK:
            raise HTTPException(422, f"value must be one of {', '.join(ops.FEEDBACK)} or null")
        async with conn() as c:
            if not await ops.set_feedback(c, lid, sid, value):
                raise HTTPException(404, "that listing has no match for that search")
        await audit(actor, "listing.feedback", f"listing:{lid}", {"search_id": sid, "value": value})
        return ok(id=lid)

    @r.put("/listings/{lid}/outcome")
    async def outcome(lid: int, request: Request, actor: str = Depends(_auth)):
        b = await body(request)
        o = {"decision": b.get("decision"),
             "purchase_price": _dec(b.get("purchase_price"), "purchase_price"),
             "extra_costs": _dec(b.get("extra_costs"), "extra_costs"),
             "arrival_condition": _opt_text(b.get("arrival_condition"), "arrival_condition"),
             "booted": _opt_bool(b.get("booted"), "booted"),
             "actual_ram_gb": _opt_int(b.get("actual_ram_gb"), "actual_ram_gb"),
             "linux_ok": _opt_bool(b.get("linux_ok"), "linux_ok"),
             "benchmark": _opt_text(b.get("benchmark"), "benchmark"),
             "idle_watts": _dec(b.get("idle_watts"), "idle_watts"),
             "load_watts": _dec(b.get("load_watts"), "load_watts"),
             "reliability_note": _opt_text(b.get("reliability_note"), "reliability_note"),
             "notes": _opt_text(b.get("notes"), "notes", 10000)}
        await _need_listing(lid)
        try:
            async with conn() as c:
                await ops.save_outcome(c, lid, o)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        except errors.NumericValueOutOfRange:
            raise HTTPException(422, "a number is out of range") from None
        await audit(actor, "listing.outcome", f"listing:{lid}", {"decision": o["decision"]})
        return ok(id=lid)

    # ---- settings and channels ---------------------------------------------------
    @r.put("/settings/{key}")
    async def settings_put(key: str, request: Request, actor: str = Depends(_auth)):
        if key not in DEFAULTS:
            raise HTTPException(404, "no such settings section")
        b = await body(request)
        value = b.get("value")
        if not isinstance(value, dict):
            raise HTTPException(422, "value must be a JSON object")
        async with conn() as c:
            await ops.save_settings(c, key, value)
        state["settings"].invalidate()
        await audit(actor, "settings.save", f"settings:{key}", {"value": value})
        return ok(key=key)

    @r.delete("/settings/{key}")
    async def settings_reset(key: str, actor: str = Depends(_auth)):
        if key not in DEFAULTS:
            raise HTTPException(404, "no such settings section")
        async with conn() as c:
            await ops.reset_settings(c, key)
        state["settings"].invalidate()
        await audit(actor, "settings.reset", f"settings:{key}", {})
        return ok(key=key)

    @r.post("/channels")
    async def channel_create(request: Request, actor: str = Depends(_auth)):
        return await _channel_save(None, await body(request), actor)

    @r.put("/channels/{cid}")
    async def channel_update(cid: int, request: Request, actor: str = Depends(_auth)):
        return await _channel_save(cid, await body(request), actor)

    async def _channel_save(cid: int | None, b: dict[str, Any], actor: str) -> JSONResponse:
        name = _opt_text(b.get("name"), "name", 100)
        url = _opt_text(b.get("url"), "url", 2000)
        enabled = _opt_bool(b.get("enabled", True), "enabled")
        if not name:
            raise HTTPException(422, "name is required")
        try:
            async with conn() as c:
                new = await ops.save_channel(c, cid, name, url, enabled is not False)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        except errors.UniqueViolation:
            raise HTTPException(409, f"a channel named {name!r} already exists") from None
        if new is None:
            raise HTTPException(404, "no such channel")
        # The URL may hold a credential: record only whether it changed.
        await audit(actor, "channel.create" if cid is None else "channel.update", f"channel:{new}",
                    {"name": name, "enabled": enabled is not False, "url_changed": url is not None})
        return ok(id=new)

    @r.delete("/channels/{cid}")
    async def channel_delete(cid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            if not await ops.delete_channel(c, cid):
                raise HTTPException(404, "no such channel")
        await audit(actor, "channel.delete", f"channel:{cid}", {})
        return ok(id=cid)

    @r.post("/channels/{cid}/test")
    async def channel_test(cid: int, actor: str = Depends(_auth)):
        async with conn() as c:
            cur = await c.execute("SELECT url FROM notification_channels WHERE id = %s", (cid,))
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "no such channel")
        try:
            await state["notifier"].send_test(row["url"])
        except Exception as e:  # noqa: BLE001
            await audit(actor, "channel.test", f"channel:{cid}", {"error": type(e).__name__}, 502)
            raise HTTPException(502, f"test failed: {type(e).__name__}") from None
        await audit(actor, "channel.test", f"channel:{cid}", {})
        return ok(id=cid)

    return r
