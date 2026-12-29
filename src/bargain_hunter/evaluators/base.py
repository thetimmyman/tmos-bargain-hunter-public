"""Evaluator plugin contract and the shared, source-neutral filter stage.

The engine runs: generic filters (here) -> evaluator.quick (summary only) ->
optional detail fetch -> evaluator.evaluate -> scoring. Anything
domain-specific (CPUs, RAM, defects) belongs to an evaluator plugin.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

from bargain_hunter.models import Evaluation, Listing


@dataclass
class SearchSpec:
    """A saved search as the engine sees it (one DB row)."""

    id: int
    name: str
    keywords: str
    source: str = "ebay"
    exclude_keywords: list[str] = field(default_factory=list)
    category_ids: list[str] = field(default_factory=list)
    listing_types: list[str] = field(default_factory=lambda: ["FIXED_PRICE", "BEST_OFFER", "AUCTION"])
    condition_ids: list[str] = field(default_factory=list)
    max_delivered_price: Decimal | None = None
    item_location_country: str | None = None
    seller_min_feedback_pct: Decimal | None = None
    seller_min_feedback_score: int | None = None
    seller_exclude: list[str] = field(default_factory=list)
    evaluator: str = "generic"
    requirements: dict[str, Any] = field(default_factory=dict)
    notify_channel_ids: list[int] = field(default_factory=list)
    notify_min_tier: str = "strong"
    notify_min_score: int = 0
    price_drop_alert_pct: Decimal = Decimal(10)
    poll_interval_s: int = 300
    priority: int = 2

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "SearchSpec":
        names = cls.__dataclass_fields__.keys()
        return cls(**{k: v for k, v in row.items() if k in names and v is not None})

    @property
    def best_offer_headroom(self) -> Decimal:
        pct = self.requirements.get("best_offer_headroom_pct", 20)
        return Decimal(str(pct)) / 100 if "BEST_OFFER" in self.listing_types else Decimal(0)


FormField = dict[str, Any]


class Evaluator(Protocol):
    name: str
    label: str

    def form_fields(self) -> list[FormField]:
        """Requirement fields for the saved-search editor, rendered generically."""
        ...

    def default_requirements(self) -> dict[str, Any]: ...

    def quick(self, listing: Listing, search: SearchSpec, settings: dict[str, Any]) -> Evaluation | None:
        """Cheap, summary-only check. Return a reject Evaluation to drop the
        listing before any detail fetch, or None to continue."""
        ...

    def wants_details(self, listing: Listing, search: SearchSpec) -> bool: ...

    def evaluate(self, listing: Listing, search: SearchSpec, settings: dict[str, Any]) -> Evaluation: ...


def _word_in(needle: str, hay: str) -> bool:
    return re.search(r"(?<![a-z0-9])" + re.escape(needle.lower().strip()) + r"(?![a-z0-9])", hay) is not None


def generic_filter(listing: Listing, search: SearchSpec) -> str | None:
    """Mandatory, source-neutral checks. Returns a reject reason or None."""
    title = listing.title.lower()
    for word in search.exclude_keywords:
        if word.strip() and _word_in(word, title):
            return f"title contains excluded keyword '{word.strip()}'"
    # eBay applies the category in the query; this keeps it when listings already seen are re-evaluated.
    if search.category_ids and listing.category_ids and not set(listing.category_ids) & set(search.category_ids):
        return "outside the search's categories"
    if search.listing_types and not set(listing.buying_options) & set(search.listing_types):
        return f"listing type {'/'.join(listing.buying_options) or 'unknown'} not wanted"
    delivered = listing.delivered_price
    if search.max_delivered_price is not None and delivered is not None:
        cap = search.max_delivered_price
        best_offer = "BEST_OFFER" in listing.buying_options and "BEST_OFFER" in search.listing_types
        if best_offer:
            # Round the raised cap to the nearest cent: an unrounded 99.99 × 1.2 =
            # 119.988 rejected a $119.99 listing while the reason said "delivered
            # $119.99 exceeds $119.99" (2026-10 calibration).
            cap = (cap * (1 + search.best_offer_headroom)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if delivered > cap:
            return f"delivered ${delivered:.2f} exceeds ${cap:.2f}"
    if delivered is None and not listing.is_auction:
        return "no price"
    fb = listing.seller_feedback_pct
    if search.seller_min_feedback_pct is not None and fb is not None and fb < search.seller_min_feedback_pct:
        return f"seller feedback {fb}% below {search.seller_min_feedback_pct}%"
    sc = listing.seller_feedback_score
    if search.seller_min_feedback_score is not None and sc is not None and sc < search.seller_min_feedback_score:
        return f"seller feedback score {sc} below {search.seller_min_feedback_score}"
    if listing.seller_username and listing.seller_username.lower() in {s.lower() for s in search.seller_exclude}:
        return "seller excluded"
    if search.item_location_country and listing.location_country and listing.location_country != search.item_location_country:
        return f"located in {listing.location_country}"
    return None
