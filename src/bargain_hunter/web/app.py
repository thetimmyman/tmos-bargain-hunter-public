"""Dashboard: deal feed, saved-search editor, deal details, watchlist,
performance and settings. Server-rendered; every save notifies the worker so
changes apply on its next cycle without a restart."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from importlib import resources
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from urllib.parse import quote
from psycopg_pool import AsyncConnectionPool

from bargain_hunter import db, evaluators, profiles
from bargain_hunter.web import api, ops
from bargain_hunter.evaluators.hardware.catalog import default_catalog
from bargain_hunter.evaluators.hardware import damage
from bargain_hunter.notify import Notifier
from bargain_hunter.settings import DEFAULTS, Settings

log = logging.getLogger(__name__)
UTC = timezone.utc
_pkg = resources.files("bargain_hunter").joinpath("web")
templates = Jinja2Templates(directory=str(_pkg.joinpath("templates")))

LISTING_TYPES = [("FIXED_PRICE", "Buy It Now"), ("BEST_OFFER", "Best Offer"), ("AUCTION", "Auction")]
CONDITIONS = [("1000", "New"), ("1500", "Open box"), ("2000", "Certified refurbished"), ("2500", "Seller refurbished"),
              ("3000", "Used"), ("7000", "For parts or not working")]


def _ago(ts: datetime | None) -> str:
    if not ts:
        return "never"
    s = (datetime.now(UTC) - ts).total_seconds()
    if s < 0:
        s = -s
        return f"in {int(s // 60)}m" if s < 3600 else f"in {s / 3600:.1f}h"
    if s < 90:
        return f"{int(s)}s ago"
    if s < 5400:
        return f"{int(s // 60)}m ago"
    if s < 172800:
        return f"{s / 3600:.1f}h ago"
    return f"{int(s // 86400)}d ago"


def _money(v: Any) -> str:
    return "?" if v is None else f"${float(v):,.2f}"


templates.env.filters["ago"] = _ago
templates.env.filters["money"] = _money
templates.env.globals["TIERS"] = ["exceptional", "strong", "review"]


def create_app(pool: AsyncConnectionPool | None = None, *, run_migrations: bool = True) -> FastAPI:
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        p = pool or db.make_pool()
        await p.open()
        if run_migrations:
            async with p.connection() as conn:
                await db.migrate(conn)
                await profiles.ensure_defaults(conn)
        state["pool"] = p
        state["settings"] = Settings(ttl_s=0)
        state["notifier"] = Notifier()
        yield
        await state["notifier"].aclose()
        if pool is None:
            await p.close()

    app = FastAPI(title="Bargain hunter", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(_pkg.joinpath("static"))), name="static")

    def conn():
        return state["pool"].connection()

    async def render(request: Request, name: str, ctx: dict[str, Any]) -> HTMLResponse:
        async with conn() as c:
            cur = await c.execute("SELECT count(*) AS n FROM notifications WHERE read_at IS NULL AND kind <> 'test'")
            unread = (await cur.fetchone())["n"]
        return templates.TemplateResponse(request, name, {"unread": unread, "path": request.url.path, **ctx})

    # ---- deal feed -----------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def feed(request: Request, tier: str = "", search: int = 0, show: str = "deals"):
        async with conn() as c:
            rows = await ops.feed_rows(c, tier=tier, search=search, show=show)
            cur = await c.execute("SELECT id, name FROM saved_searches ORDER BY name")
            searches = await cur.fetchall()
            await c.execute("UPDATE notifications SET read_at = now() WHERE read_at IS NULL")
        return await render(request, "feed.html", {"rows": rows, "searches": searches, "tier": tier, "search": search, "show": show})

    @app.get("/listings/{lid}", response_class=HTMLResponse)
    async def listing_detail(request: Request, lid: int):
        async with conn() as c:
            b = await ops.listing_bundle(c, lid)
        if not b:
            raise HTTPException(404)
        listing = b["listing"]
        stale = listing["last_seen_at"] and (datetime.now(UTC) - listing["last_seen_at"]).total_seconds() > 6 * 3600
        return await render(request, "listing.html", {"l": listing, "matches": b["matches"], "history": b["history"],
                                                      "analyses": b["analyses"], "notes": b["notes"], "outcome": b["outcome"],
                                                      "stale": stale})

    @app.post("/listings/{lid}/watch")
    async def watch(lid: int, on: str = Form("1"), note: str = Form(""), target_price: str = Form("")):
        async with conn() as c:
            await ops.set_watch(c, lid, on == "1", note, _dec(target_price))
        return RedirectResponse(f"/listings/{lid}", status_code=303)

    @app.post("/listings/{lid}/feedback")
    async def feedback(lid: int, search_id: int = Form(...), value: str = Form(...)):
        async with conn() as c:
            await ops.set_feedback(c, lid, search_id, value)
        return RedirectResponse(f"/listings/{lid}", status_code=303)

    @app.post("/listings/{lid}/outcome")
    async def outcome(request: Request, lid: int):
        f = await request.form()

        def b(k: str) -> bool | None:
            return {"yes": True, "no": False}.get(str(f.get(k, "")))

        o = {"decision": f.get("decision", "purchased"), "purchase_price": _dec(f.get("purchase_price")),
             "extra_costs": _dec(f.get("extra_costs")), "arrival_condition": f.get("arrival_condition") or None,
             "booted": b("booted"), "actual_ram_gb": _int(f.get("actual_ram_gb")), "linux_ok": b("linux_ok"),
             "benchmark": f.get("benchmark") or None, "idle_watts": _dec(f.get("idle_watts")),
             "load_watts": _dec(f.get("load_watts")), "reliability_note": f.get("reliability_note") or None,
             "notes": f.get("notes") or None}
        try:
            async with conn() as c:
                await ops.save_outcome(c, lid, o)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return RedirectResponse(f"/listings/{lid}", status_code=303)

    # ---- saved searches --------------------------------------------------------
    @app.get("/searches", response_class=HTMLResponse)
    async def searches(request: Request):
        async with conn() as c:
            rows = await ops.searches_with_counts(c)
        return await render(request, "searches.html", {"rows": rows})

    async def _form_ctx(search: dict[str, Any]) -> dict[str, Any]:
        async with conn() as c:
            cur = await c.execute("SELECT id, name, enabled FROM notification_channels ORDER BY name")
            channels = await cur.fetchall()
        ev = evaluators.get(search.get("evaluator") or "hardware")
        req = {**ev.default_requirements(), **(search.get("requirements") or {})}
        return {"s": search, "channels": channels, "ev": ev, "req": req, "fields": ev.form_fields(),
                "evaluators": evaluators.REGISTRY, "listing_types": LISTING_TYPES, "conditions": CONDITIONS,
                "req_json": json.dumps(req, indent=2)}

    @app.get("/searches/new", response_class=HTMLResponse)
    async def search_new(request: Request, evaluator: str = "hardware"):
        ev = evaluators.get(evaluator)
        s = {"id": None, "name": "", "description": "", "source": "ebay", "enabled": True, "keywords": "", "exclude_keywords": [],
             "category_ids": [], "listing_types": [t for t, _ in LISTING_TYPES], "condition_ids": [], "max_delivered_price": None,
             "item_location_country": "US", "seller_min_feedback_pct": None, "seller_min_feedback_score": None,
             "seller_exclude": [], "poll_interval_s": 300, "priority": 2, "evaluator": ev.name,
             "requirements": ev.default_requirements(), "notify_channel_ids": [], "notify_min_tier": "strong",
             "notify_min_score": 0, "price_drop_alert_pct": 10, "expires_at": None, "pause_after_matches": None}
        return await render(request, "search_form.html", await _form_ctx(s))

    @app.get("/searches/{sid}", response_class=HTMLResponse)
    async def search_edit(request: Request, sid: int):
        async with conn() as c:
            cur = await c.execute("SELECT * FROM saved_searches WHERE id = %s", (sid,))
            s = await cur.fetchone()
        if not s:
            raise HTTPException(404)
        return await render(request, "search_form.html", await _form_ctx(dict(s)))

    @app.post("/searches/save")
    async def search_save(request: Request):
        form = await request.form()
        try:
            values = parse_search_form(form)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        async with conn() as c:
            await ops.save_search(c, values, _int(form.get("id")))
        return RedirectResponse("/searches", status_code=303)

    @app.post("/searches/{sid}/toggle")
    async def search_toggle(sid: int):
        async with conn() as c:
            await ops.set_search_enabled(c, sid)
        return RedirectResponse("/searches", status_code=303)

    @app.post("/searches/{sid}/clone")
    async def search_clone(sid: int):
        async with conn() as c:
            new = await ops.clone_search(c, sid)
        return RedirectResponse(f"/searches/{new}" if new else "/searches", status_code=303)

    @app.post("/searches/{sid}/delete")
    async def search_delete(sid: int):
        async with conn() as c:
            await ops.delete_search(c, sid)
        return RedirectResponse("/searches", status_code=303)

    @app.post("/searches/{sid}/run")
    async def search_run_now(sid: int):
        async with conn() as c:
            await ops.run_search_now(c, sid)
        return RedirectResponse("/searches", status_code=303)

    # ---- watchlist -------------------------------------------------------------
    @app.get("/watchlist", response_class=HTMLResponse)
    async def watchlist(request: Request):
        async with conn() as c:
            rows = await ops.watchlist_rows(c)
        return await render(request, "watchlist.html", {"rows": rows})

    # ---- performance -----------------------------------------------------------
    @app.get("/performance", response_class=HTMLResponse)
    async def performance(request: Request):
        async with conn() as c:
            data = await ops.performance(c)
        return await render(request, "performance.html", data)

    # ---- settings --------------------------------------------------------------
    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request, saved: str = "", error: str = ""):
        import os
        async with conn() as c:
            data = await state["settings"].load(c)
            cur = await c.execute("SELECT * FROM notification_channels ORDER BY name")
            channels = await cur.fetchall()
        creds = {"ebay": bool(os.environ.get("EBAY_CLIENT_ID") and os.environ.get("EBAY_CLIENT_SECRET")),
                 "ebay_env": os.environ.get("EBAY_ENVIRONMENT", "production"),
                 "buyer_postal": bool(os.environ.get("EBAY_BUYER_POSTAL"))}
        sections = {k: json.dumps(data[k], indent=2) for k in DEFAULTS}
        return await render(request, "settings.html", {"sections": sections, "channels": channels, "creds": creds,
                                                       "saved": saved, "error": error})

    @app.post("/settings/{key}")
    async def settings_save(key: str, value: str = Form(...)):
        try:
            parsed = json.loads(value)
            if not isinstance(parsed, dict):
                raise ValueError("must be a JSON object")
        except ValueError as e:
            return RedirectResponse(f"/settings?error={quote(f'{key}: {e}')}", status_code=303)
        try:
            async with conn() as c:
                await ops.save_settings(c, key, parsed)
        except KeyError:
            raise HTTPException(404) from None
        return RedirectResponse(f"/settings?saved={key}", status_code=303)

    @app.post("/settings/{key}/reset")
    async def settings_reset(key: str):
        async with conn() as c:
            await ops.reset_settings(c, key)
        return RedirectResponse(f"/settings?saved={key}", status_code=303)

    @app.post("/channels/save")
    async def channel_save(id: str = Form(""), name: str = Form(...), url: str = Form(...), enabled: str = Form("")):
        async with conn() as c:
            await ops.save_channel(c, _int(id), name, url, bool(enabled))
        return RedirectResponse("/settings?saved=channels", status_code=303)

    @app.post("/channels/{cid}/delete")
    async def channel_delete(cid: int):
        async with conn() as c:
            await ops.delete_channel(c, cid)
        return RedirectResponse("/settings?saved=channels", status_code=303)

    @app.post("/channels/{cid}/test")
    async def channel_test(cid: int):
        async with conn() as c:
            cur = await c.execute("SELECT url FROM notification_channels WHERE id = %s", (cid,))
            row = await cur.fetchone()
        if not row:
            raise HTTPException(404)
        try:
            await state["notifier"].send_test(row["url"])
        except Exception as e:  # noqa: BLE001
            return RedirectResponse(f"/settings?error={quote('test failed: ' + type(e).__name__)}", status_code=303)
        return RedirectResponse("/settings?saved=test%20sent", status_code=303)

    # ---- catalog ---------------------------------------------------------------
    @app.get("/catalog", response_class=HTMLResponse)
    async def catalog(request: Request, q: str = "", min_cores: int = 0):
        cat = default_catalog()
        cpus, models = cat.search(q)
        cpus = [c for c in cpus if c.cores >= min_cores]
        return await render(request, "catalog.html", {"cpus": cpus, "models": models, "q": q, "min_cores": min_cores,
                                                      "defects": damage.DEFECTS})

    @app.get("/api/catalog/cpus")
    async def catalog_api(min_cores: int = 0, vendor: str | None = None):
        return [c.__dict__ for c in default_catalog().qualifying_cpus(min_cores, vendor)]

    # ---- health / metrics ------------------------------------------------------
    @app.get("/healthz")
    async def healthz():
        try:
            async with conn() as c:
                cur = await c.execute("SELECT name, extract(epoch FROM now() - at) AS age FROM heartbeats")
                beats = {r["name"]: float(r["age"]) for r in await cur.fetchall()}
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": type(e).__name__}, status_code=503)
        poller_ok = beats.get("poller", 1e9) < 300
        return JSONResponse({"ok": True, "db": True, "poller_fresh": poller_ok, "heartbeat_age_s": beats})

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics():
        async with conn() as c:
            cur = await c.execute(
                """SELECT (SELECT count(*) FROM saved_searches WHERE enabled) AS searches_enabled,
                     (SELECT coalesce(sum(calls), 0) FROM api_usage WHERE day = (now() AT TIME ZONE 'America/Los_Angeles')::date) AS api_calls_today,
                     (SELECT count(*) FROM listings WHERE status = 'active') AS listings_active,
                     (SELECT count(*) FROM notifications WHERE status = 'sent') AS notifications_sent,
                     (SELECT count(*) FROM notifications WHERE status = 'pending') AS notifications_pending,
                     (SELECT count(*) FROM notifications WHERE status = 'failed') AS notifications_failed,
                     (SELECT coalesce(extract(epoch FROM now() - max(at)), -1) FROM heartbeats WHERE name = 'poller') AS poller_heartbeat_age_seconds,
                     (SELECT coalesce(percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms), 0) FROM notifications
                       WHERE sent_at > now() - interval '7 days') AS alert_latency_ms_p50""")
            r = await cur.fetchone()
        return "".join(f"bargain_hunter_{k} {float(v)}\n" for k, v in r.items())

    app.include_router(api.router(conn, state))
    return app


def _dec(v: Any) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v))
    except InvalidOperation:
        return None


def _int(v: Any) -> int | None:
    try:
        return int(str(v)) if v not in (None, "") else None
    except ValueError:
        return None


def _csv(v: Any) -> list[str]:
    return [x.strip() for x in str(v or "").replace("\n", ",").split(",") if x.strip()]


def parse_search_form(form: Any) -> dict[str, Any]:
    """Form fields -> saved_searches column values. Raises ValueError."""
    name = str(form.get("name", "")).strip()
    keywords = str(form.get("keywords", "")).strip()
    if not name:
        raise ValueError("name is required")
    if not keywords:
        raise ValueError("keywords are required")
    if len(keywords) > 100:
        raise ValueError("eBay limits keywords to 100 characters")
    ev = evaluators.get(str(form.get("evaluator", "generic")))
    raw_json = str(form.get("requirements_json", "")).strip()
    if form.get("use_json") and raw_json:
        try:
            req = json.loads(raw_json)
        except json.JSONDecodeError as e:
            raise ValueError(f"requirements JSON: {e}") from e
    else:
        req = {}
        for f in ev.form_fields():
            k, t = f["key"], f["type"]
            if t == "multiselect":
                req[k] = form.getlist(f"req.{k}")
            elif t == "bool":
                req[k] = form.get(f"req.{k}") == "on"
            elif t == "int":
                v = _int(form.get(f"req.{k}"))
                if v is not None:
                    req[k] = v
            elif t == "number":
                v = _dec(form.get(f"req.{k}"))
                if v is not None:
                    req[k] = float(v)
            else:
                v = form.get(f"req.{k}")
                if v not in (None, ""):
                    req[k] = v
    interval = _int(form.get("poll_interval_s")) or 300
    if interval < 60:
        raise ValueError("poll interval must be at least 60 seconds")
    expires = str(form.get("expires_at", "")).strip()
    return {
        "name": name,
        "description": str(form.get("description", "")),
        "source": str(form.get("source", "ebay")),
        "enabled": form.get("enabled") == "on",
        "keywords": keywords,
        "exclude_keywords": _csv(form.get("exclude_keywords")),
        "category_ids": _csv(form.get("category_ids"))[:1],
        "listing_types": form.getlist("listing_types") or ["FIXED_PRICE"],
        "condition_ids": form.getlist("condition_ids"),
        "max_delivered_price": _dec(form.get("max_delivered_price")),
        "item_location_country": (str(form.get("item_location_country", "")).strip().upper() or None),
        "seller_min_feedback_pct": _dec(form.get("seller_min_feedback_pct")),
        "seller_min_feedback_score": _int(form.get("seller_min_feedback_score")),
        "seller_exclude": _csv(form.get("seller_exclude")),
        "poll_interval_s": interval,
        "priority": min(3, max(1, _int(form.get("priority")) or 2)),
        "evaluator": ev.name,
        "requirements": req,
        "notify_channel_ids": [int(x) for x in form.getlist("notify_channel_ids")],
        "notify_min_tier": str(form.get("notify_min_tier", "strong")),
        "notify_min_score": _int(form.get("notify_min_score")) or 0,
        "price_drop_alert_pct": _dec(form.get("price_drop_alert_pct")) or Decimal(10),
        "expires_at": expires or None,
        "pause_after_matches": _int(form.get("pause_after_matches")),
    }
