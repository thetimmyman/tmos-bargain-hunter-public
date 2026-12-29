"""Runtime settings stored in the ``settings`` table, editable from the UI.

Every key has a default here; the database holds only overrides, deep-merged
over the defaults, so new keys appear without a migration.
"""

from __future__ import annotations

import copy
import json
import time
from typing import Any

from psycopg import AsyncConnection

DEFAULTS: dict[str, Any] = {
    "polling": {
        # eBay's default Browse quota is 5,000 calls/day per keyset; keep headroom.
        "daily_budget": 4500,
        # getItem calls allowed per poll for listings that survive cheap filters.
        "detail_fetch_per_poll": 6,
        # Share of the daily budget held back for detail fetches and refreshes.
        "detail_reserve_pct": 25,
        "backoff_max_s": 3600,
        # Stretch quiet low-priority searches and shrink everything when the
        # budget runs ahead of the day.
        "adaptive": True,
        "watchlist_refresh_minutes": 360,
    },
    "scoring": {
        "weights": {"value": 0.35, "compute": 0.20, "repair_risk": 0.20, "cluster": 0.15, "confidence": 0.10},
        "tiers": {"exceptional": 80, "strong": 62, "review": 40},
        # Exceptional also needs the delivered price at or below this share of
        # the risk-adjusted value.
        "exceptional_max_price_ratio": 0.65,
        # An auction's current bid is not the price you pay: a $9.99 opening bid
        # on a 7-day auction is an invitation, not a bargain. Auctions are capped
        # here however cheap the bid looks (2026-10 calibration: both exceptional
        # auctions were marked "Not a deal").
        "auction_max_tier": "strong",
    },
    "hardware": {
        "valuation": {
            "base_value": 20,
            "per_core": 11,
            "smt_bonus": 6,
            "arch_multiplier": {
                "Zen": 0.7, "Zen+": 0.8, "Zen 2": 1.0, "Zen 3": 1.2, "Zen 3+": 1.3, "Zen 4": 1.45,
                "Coffee Lake": 0.8, "Comet Lake": 0.85, "Tiger Lake": 0.95, "Alder Lake": 1.0, "Raptor Lake": 1.1,
            },
            "extra_costs": {
                "missing_charger": 15, "missing_ssd": 20, "missing_cooling": 25, "missing_ram": 0,
                "battery_issue": 0, "broken_screen": 0,
            },
            # Probability the board works, by what the listing claims.
            "success_probability": {"claimed_working": 0.9, "unknown": 0.65, "claimed_broken": 0.15},
            "defect_penalty": {"chassis_damage": 0.03, "damaged_hinge": 0.02, "missing_cooling": 0.05, "cosmetic": 0.0},
            "min_margin_pct": 15,
        },
    },
    "tax": {"estimate": False, "rate_pct": 0.0},
    "llm": {
        "enabled": False,
        "base_url": "http://host.docker.internal:11434/v1",
        "model": "qwen3.8:27b",
        "vision_model": "",
        "timeout_s": 180,
        # "ollama" talks to /api/chat so the think switch below is honoured; "openai"
        # is the portable route for llama-server or compatible services, which ignore it.
        "transport": "ollama",
        # The shared model reasons out loud by default: the same listing costs
        # ~4,400 generated tokens with reasoning on and ~270 with it off, on the
        # single slot everything else on the box shares (measured on qwen3.8:27b,
        # 2026-10). The answer is a short JSON object, so reasoning stays off.
        "thinking": False,
        "max_per_hour": 30,
        "min_tier": "review",
    },
    "notify": {"dashboard": True, "update_on_analysis": True, "max_update_per_listing": 2},
    "retention": {"ended_listing_days": 3, "rejected_listing_days": 7, "raw_json_hours": 24, "poll_runs_days": 30},
    # Opting out of eBay's account-deletion notifications means storing no
    # eBay user identifiers. Turning this on requires subscribing instead.
    "privacy": {"store_seller_ids": False},
}


def deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Settings:
    """Read-through cache; the worker reloads on config-change notifications."""

    def __init__(self, ttl_s: float = 15.0):
        self.ttl_s = ttl_s
        self._data: dict[str, Any] | None = None
        self._at = 0.0

    def invalidate(self) -> None:
        self._data = None

    async def load(self, conn: AsyncConnection) -> dict[str, Any]:
        if self._data is not None and time.monotonic() - self._at < self.ttl_s:
            return self._data
        cur = await conn.execute("SELECT key, value FROM settings")
        overrides = {}
        for r in await cur.fetchall():
            overrides[r["key"]] = r["value"]
        self._data = deep_merge(DEFAULTS, overrides)
        self._at = time.monotonic()
        return self._data


async def save_section(conn: AsyncConnection, key: str, value: dict[str, Any]) -> None:
    if key not in DEFAULTS:
        raise KeyError(key)
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES (%s, %s::jsonb)"
        " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (key, json.dumps(value)),
    )
