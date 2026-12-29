"""First-run defaults: the editable "High-Core Laptop Rescue" profile and,
when an ntfy URL is configured, a phone channel. Seeded once; deleting them
later does not bring them back."""

from __future__ import annotations

import json
import os

from psycopg import AsyncConnection

from bargain_hunter.evaluators.hardware.evaluator import HardwareEvaluator

PRIORITY_MODELS = [
    "HP EliteBook 845 G7", "HP EliteBook 845 G8", "HP EliteBook 845 G9",
    "HP ProBook 445 G7", "HP ProBook 445 G8", "HP ProBook 445 G9",
    "Lenovo ThinkPad L14 Gen 1 AMD", "Lenovo ThinkPad L14 Gen 2 AMD",
    "Lenovo ThinkPad L14 Gen 3 AMD", "Lenovo ThinkPad L14 Gen 4 AMD",
]

# eBay category 177 is "PC Laptops & Netbooks" (editable in the UI; one
# category per search is all the Browse API accepts).
DEFAULT_SEARCHES = [
    {
        "name": "High-Core Laptop Rescue — Under $100",
        "description": "Six-plus-core business laptops for headless k3s workers. Screen, keyboard, battery, RAM and SSD "
                       "may be missing; the board must work.",
        "keywords": "ryzen",
        "category_ids": ["177"],
        "max_delivered_price": "99.99",
        "item_location_country": "US",
        "poll_interval_s": 180,
        "priority": 1,
        "exclude_keywords": ["chromebook", "lot of", "empty box"],
    },
    {
        "name": "High-Core Board Rescue — Ryzen motherboards",
        "description": "Bare laptop motherboards with a soldered six-plus-core CPU.",
        "keywords": "laptop motherboard ryzen",
        "category_ids": [],
        "max_delivered_price": "99.99",
        "item_location_country": "US",
        "poll_interval_s": 300,
        "priority": 2,
        "exclude_keywords": ["desktop", "am4", "am5"],
    },
    {
        "name": "Six-core Intel business laptops",
        "description": "Dell Latitude and similar machines with six-core Intel H/U parts.",
        "keywords": "(10850h, 10750h, 10810u, 1260p, 1240p, 1250p)",
        "category_ids": ["177"],
        "max_delivered_price": "99.99",
        "item_location_country": "US",
        "poll_interval_s": 600,
        "priority": 3,
        "exclude_keywords": ["chromebook", "lot of"],
    },
]


async def ensure_defaults(conn: AsyncConnection) -> bool:
    cur = await conn.execute("SELECT 1 FROM settings WHERE key = '_seeded'")
    if await cur.fetchone():
        return False
    channel_ids: list[int] = []
    if os.environ.get("BH_NTFY_URL"):
        cur = await conn.execute(
            "INSERT INTO notification_channels (name, url) VALUES ('Phone (ntfy)', 'env:BH_NTFY_URL')"
            " ON CONFLICT (name) DO UPDATE SET url = EXCLUDED.url RETURNING id")
        channel_ids.append((await cur.fetchone())["id"])
    hw = HardwareEvaluator()
    for s in DEFAULT_SEARCHES:
        req = {**hw.default_requirements(), "priority_models": PRIORITY_MODELS}
        await conn.execute(
            """INSERT INTO saved_searches (name, description, keywords, category_ids, max_delivered_price, item_location_country,
                 poll_interval_s, priority, exclude_keywords, evaluator, requirements, notify_channel_ids, notify_min_tier)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'hardware',%s::jsonb,%s,'strong') ON CONFLICT (name) DO NOTHING""",
            (s["name"], s["description"], s["keywords"], s["category_ids"], s["max_delivered_price"], s["item_location_country"],
             s["poll_interval_s"], s["priority"], s["exclude_keywords"], json.dumps(req), channel_ids))
    await conn.execute("INSERT INTO settings (key, value) VALUES ('_seeded', 'true') ON CONFLICT DO NOTHING")
    return True
