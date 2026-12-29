"""JSON API (the dashboard), against a real PostgreSQL."""

from __future__ import annotations

import json

import pytest

from test_web_db import client, seed

TOKEN = "t" * 32
H = {"Authorization": f"Bearer {TOKEN}", "X-Actor": "dashboard@example.test"}


@pytest.fixture(autouse=True)
def api_token(monkeypatch):
    monkeypatch.setenv("BH_API_TOKEN", TOKEN)


def search_body(**over):
    b = {"name": "Ryzen boards", "keywords": "ryzen laptop motherboard", "evaluator": "hardware", "enabled": True,
         "listing_types": ["FIXED_PRICE", "BEST_OFFER"], "condition_ids": ["7000"], "max_delivered_price": "80",
         "exclude_keywords": ["lot", "box only"], "poll_interval_s": 600, "priority": 1,
         "requirements": {"min_cores": 8}, "notify_channel_ids": [], "notify_min_tier": "strong"}
    return {**b, **over}


async def actions(conn):
    cur = await conn.execute("SELECT actor, action, target, detail, status FROM api_actions ORDER BY id")
    return await cur.fetchall()


async def test_token_is_required(pool, conn, monkeypatch):
    async with client(pool) as c:
        assert (await c.get("/api/v1/overview")).status_code == 401
        assert (await c.get("/api/v1/overview", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await c.post("/api/v1/searches", json=search_body())).status_code == 401
        monkeypatch.delenv("BH_API_TOKEN")
        r = await c.get("/api/v1/overview", headers=H)
        assert r.status_code == 503 and "BH_API_TOKEN" in r.json()["detail"]
    cur = await conn.execute("SELECT count(*) AS n FROM saved_searches")
    assert (await cur.fetchone())["n"] == 0


async def test_overview_feed_and_detail(pool, conn, tmp_path):
    spec = await seed(pool, conn, tmp_path)
    async with client(pool) as c:
        o = (await c.get("/api/v1/overview", headers=H)).json()
        assert o["budget"]["daily_budget"] == 4500
        assert {s["name"] for s in o["searches"]} >= {spec.name}
        deal = next(f for f in o["feed"] if "845 G8" in f["title"])
        assert deal["delivered"] == 62.0 and deal["decision"] != "reject"
        assert "raw" not in deal and "seller_username" not in deal
        rejected = (await c.get("/api/v1/feed?show=rejected", headers=H)).json()["items"]
        assert any("liquid" in (x["reject_reason"] or "").lower() or "liquid" in x["title"].lower() for x in rejected)
        d = (await c.get(f"/api/v1/listings/{deal['id']}", headers=H)).json()
        assert d["listing"]["title"] == deal["title"] and "raw" not in d["listing"]
        provs = {f["provenance"] for f in d["matches"][0]["evaluation"]["findings"]}
        assert "verified" in provs
        assert (await c.get("/api/v1/listings/999999", headers=H)).status_code == 404
        perf = (await c.get("/api/v1/performance", headers=H)).json()
        assert perf["rows"] and "reasons" in perf
        schema = (await c.get("/api/v1/schema", headers=H)).json()
        assert {e["name"] for e in schema["evaluators"]} == {"generic", "hardware"}


async def test_search_lifecycle_is_audited(pool, conn):
    async with client(pool) as c:
        r = await c.post("/api/v1/searches", headers=H, json=search_body())
        assert r.status_code == 200, r.text
        sid = r.json()["id"]
        row = (await c.get(f"/api/v1/searches/{sid}", headers=H)).json()
        assert row["exclude_keywords"] == ["lot", "box only"] and row["requirements"] == {"min_cores": 8}
        assert row["max_delivered_price"] == 80.0 and row["poll_interval_s"] == 600

        assert (await c.post("/api/v1/searches", headers=H, json=search_body())).status_code == 409
        assert (await c.post("/api/v1/searches", headers=H, json=search_body(name="x", poll_interval_s=10))).status_code == 422
        assert (await c.post("/api/v1/searches", headers=H, json=search_body(name="y", evaluator="nope"))).status_code == 422
        assert (await c.post("/api/v1/searches", headers=H, json=search_body(name="z", notify_min_tier="gold"))).status_code == 422
        assert (await c.post("/api/v1/searches", headers=H, json=search_body(name="w", keywords=""))).status_code == 422

        r = await c.put(f"/api/v1/searches/{sid}", headers=H, json=search_body(max_delivered_price="70", enabled=False))
        assert r.status_code == 200
        assert (await c.get(f"/api/v1/searches/{sid}", headers=H)).json()["enabled"] is False
        assert (await c.put("/api/v1/searches/9999", headers=H, json=search_body(name="q"))).status_code == 404

        assert (await c.put(f"/api/v1/searches/{sid}/enabled", headers=H, json={"enabled": True})).json()["enabled"] is True
        assert (await c.put(f"/api/v1/searches/{sid}/enabled", headers=H, json={"enabled": "yes"})).status_code == 422
        assert (await c.post(f"/api/v1/searches/{sid}/run", headers=H)).status_code == 200
        clone = (await c.post(f"/api/v1/searches/{sid}/clone", headers=H)).json()["id"]
        assert (await c.delete(f"/api/v1/searches/{clone}", headers=H)).status_code == 200
        assert (await c.delete(f"/api/v1/searches/{clone}", headers=H)).status_code == 404

    log = await actions(conn)
    assert [a["action"] for a in log] == ["search.create", "search.update", "search.enable", "search.run",
                                          "search.clone", "search.delete"]
    assert {a["actor"] for a in log} == {"dashboard@example.test"}
    assert log[0]["target"] == f"search:{sid}"


async def test_listing_controls(pool, conn, tmp_path):
    spec = await seed(pool, conn, tmp_path)
    cur = await conn.execute("SELECT listing_id FROM search_matches WHERE search_id = %s LIMIT 1", (spec.id,))
    lid = (await cur.fetchone())["listing_id"]
    async with client(pool) as c:
        r = await c.put(f"/api/v1/listings/{lid}/watch", headers=H, json={"on": True, "note": "check hinge", "target_price": "55"})
        assert r.status_code == 200
        o = (await c.get("/api/v1/overview", headers=H)).json()
        assert o["watchlist"][0]["note"] == "check hinge" and o["watchlist"][0]["target_price"] == 55.0
        assert (await c.put(f"/api/v1/listings/{lid}/watch", headers=H, json={"target_price": "abc"})).status_code == 422

        assert (await c.put(f"/api/v1/listings/{lid}/feedback", headers=H,
                            json={"search_id": spec.id, "value": "false_positive"})).status_code == 200
        assert (await c.put(f"/api/v1/listings/{lid}/feedback", headers=H, json={"search_id": spec.id, "value": "meh"})).status_code == 422
        assert (await c.put(f"/api/v1/listings/{lid}/feedback", headers=H, json={"search_id": 9999, "value": "good"})).status_code == 404

        r = await c.put(f"/api/v1/listings/{lid}/outcome", headers=H,
                        json={"decision": "purchased", "purchase_price": "61.50", "booted": True, "actual_ram_gb": 16})
        assert r.status_code == 200, r.text
        assert (await c.put(f"/api/v1/listings/{lid}/outcome", headers=H, json={"decision": "maybe"})).status_code == 422
        assert (await c.put(f"/api/v1/listings/{lid}/outcome", headers=H, json={"decision": "missed", "booted": "yes"})).status_code == 422
        d = (await c.get(f"/api/v1/listings/{lid}", headers=H)).json()
        assert d["outcome"]["purchase_price"] == 61.5 and d["outcome"]["booted"] is True
        assert d["matches"][0]["feedback"] == "false_positive"

        assert (await c.put(f"/api/v1/listings/{lid}/watch", headers=H, json={"on": False})).status_code == 200
        assert (await c.put("/api/v1/listings/999999/watch", headers=H, json={})).status_code == 404
    assert [a["action"] for a in await actions(conn)] == ["listing.watch", "listing.feedback", "listing.outcome", "listing.unwatch"]


async def test_settings_and_channels_never_echo_urls(pool, conn):
    async with client(pool) as c:
        r = await c.put("/api/v1/settings/scoring", headers=H, json={"value": {"tiers": {"strong": 70}}})
        assert r.status_code == 200
        s = (await c.get("/api/v1/settings", headers=H)).json()
        assert s["sections"]["scoring"]["tiers"]["strong"] == 70 and "scoring" in s["overridden"]
        assert (await c.put("/api/v1/settings/scoring", headers=H, json={"value": [1]})).status_code == 422
        assert (await c.put("/api/v1/settings/nope", headers=H, json={"value": {}})).status_code == 404
        assert (await c.delete("/api/v1/settings/scoring", headers=H)).status_code == 200
        assert (await c.get("/api/v1/settings", headers=H)).json()["sections"]["scoring"]["tiers"]["strong"] == 62

        secret_url = "ntfys://user:hunter2-secret@ntfy.example/topic"
        cid = (await c.post("/api/v1/channels", headers=H, json={"name": "phone", "url": secret_url})).json()["id"]
        for path in ("/api/v1/settings", "/api/v1/schema", "/api/v1/actions"):
            text = (await c.get(path, headers=H)).text
            assert "hunter2" not in text, path
        ch = (await c.get("/api/v1/schema", headers=H)).json()["channels"][0]
        assert ch == {"id": cid, "name": "phone", "enabled": True, "kind": "ntfys"}
        assert (await c.put(f"/api/v1/channels/{cid}", headers=H, json={"name": "phone", "enabled": False})).status_code == 200
        cur = await conn.execute("SELECT url, enabled FROM notification_channels WHERE id = %s", (cid,))
        row = await cur.fetchone()
        assert row["url"] == secret_url and row["enabled"] is False
        assert (await c.post("/api/v1/channels", headers=H, json={"name": "nourl"})).status_code == 422
        assert (await c.delete(f"/api/v1/channels/{cid}", headers=H)).status_code == 200
    log = await actions(conn)
    assert [a["action"] for a in log] == ["settings.save", "settings.reset", "channel.create", "channel.update", "channel.delete"]
    assert "hunter2" not in json.dumps([a["detail"] for a in log])


async def test_hidden_listings_leave_the_feed_and_come_back_when_unhidden(pool, conn, tmp_path):
    await seed(pool, conn, tmp_path)
    async with client(pool) as c:
        feed = (await c.get("/api/v1/feed", headers=H)).json()["items"]
        lid = feed[0]["id"]
        assert feed[0]["hidden"] is False
        assert (await c.put(f"/api/v1/listings/{lid}/hidden", headers=H, json={"hidden": True})).status_code == 200
        assert lid not in [x["id"] for x in (await c.get("/api/v1/feed", headers=H)).json()["items"]]
        assert lid not in [x["id"] for x in (await c.get("/api/v1/overview", headers=H)).json()["feed"]]
        hidden = (await c.get("/api/v1/feed?show=hidden", headers=H)).json()["items"]
        assert [x["id"] for x in hidden] == [lid] and hidden[0]["hidden"] is True
        assert (await c.get(f"/api/v1/listings/{lid}", headers=H)).json()["listing"]["hidden"] is True

        assert (await c.put(f"/api/v1/listings/{lid}/hidden", headers=H, json={"hidden": "yes"})).status_code == 422
        assert (await c.put("/api/v1/listings/999999/hidden", headers=H, json={"hidden": True})).status_code == 404
        assert (await c.put(f"/api/v1/listings/{lid}/hidden", headers=H, json={"hidden": False})).status_code == 200
        assert lid in [x["id"] for x in (await c.get("/api/v1/feed", headers=H)).json()["items"]]
        assert (await c.get("/api/v1/feed?show=hidden", headers=H)).json()["items"] == []
    assert [a["action"] for a in await actions(conn)] == ["listing.hide", "listing.unhide"]
