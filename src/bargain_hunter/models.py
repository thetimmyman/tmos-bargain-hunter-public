"""Source-neutral data shapes passed between adapters, the engine and evaluators."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

TIERS = ("exceptional", "strong", "review")
TIER_RANK = {"exceptional": 3, "strong": 2, "review": 1, "none": 0}


@dataclass
class Listing:
    """One marketplace listing, normalised by a source adapter."""

    source: str
    source_item_id: str
    title: str
    url: str
    price: Decimal | None
    currency: str = "USD"
    shipping_cost: Decimal | None = None
    shipping_known: bool = False
    buying_options: list[str] = field(default_factory=list)
    current_bid: Decimal | None = None
    bid_count: int | None = None
    condition: str | None = None
    condition_id: str | None = None
    condition_description: str | None = None
    description: str | None = None
    aspects: dict[str, list[str]] = field(default_factory=dict)
    category_ids: list[str] = field(default_factory=list)
    image_url: str | None = None
    image_urls: list[str] = field(default_factory=list)
    seller_username: str | None = None
    seller_feedback_pct: Decimal | None = None
    seller_feedback_score: int | None = None
    location_country: str | None = None
    location_postal: str | None = None
    location_city: str | None = None
    item_created_at: datetime | None = None
    item_end_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    details_fetched: bool = False

    @property
    def is_auction(self) -> bool:
        return "AUCTION" in self.buying_options and "FIXED_PRICE" not in self.buying_options

    @property
    def ask_price(self) -> Decimal | None:
        """The price a buyer pays today: the current bid for a pure auction."""
        if self.is_auction and self.current_bid is not None:
            return self.current_bid
        return self.price

    @property
    def delivered_price(self) -> Decimal | None:
        """Ask plus shipping. None when the price is unknown; shipping that the
        source did not report is treated as zero here and flagged separately
        through ``shipping_known``."""
        ask = self.ask_price
        if ask is None:
            return None
        return ask + (self.shipping_cost or Decimal(0))


@dataclass
class Finding:
    """One evaluator observation. ``provenance`` says where the fact came from:
    verified (manufacturer catalog), seller (listing text/aspects), inferred
    (heuristic or model), unknown."""

    key: str
    label: str
    value: Any
    provenance: str = "unknown"
    detail: str = ""


@dataclass
class Evaluation:
    decision: str  # match | review | reject
    reject_reason: str | None = None
    findings: list[Finding] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    extra_costs: dict[str, float] = field(default_factory=dict)
    expected_value: float | None = None
    scores: dict[str, float] = field(default_factory=dict)
    score: int | None = None
    score_factors: list[dict[str, Any]] = field(default_factory=list)
    tier: str | None = None
    max_offer: float | None = None
    headline: str = ""
    needs_details: bool = False

    def finding(self, key: str) -> Finding | None:
        return next((f for f in self.findings if f.key == key), None)

    def to_json(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reject_reason": self.reject_reason,
            "findings": [f.__dict__ for f in self.findings],
            "risks": self.risks,
            "flags": self.flags,
            "extra_costs": self.extra_costs,
            "expected_value": self.expected_value,
            "scores": self.scores,
            "score": self.score,
            "score_factors": self.score_factors,
            "tier": self.tier,
            "max_offer": self.max_offer,
            "headline": self.headline,
        }
