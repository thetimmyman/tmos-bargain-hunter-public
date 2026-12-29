"""Fallback evaluator for any category: price against the search's cap only."""

from __future__ import annotations

from typing import Any

from bargain_hunter.evaluators.base import FormField, SearchSpec
from bargain_hunter.models import Evaluation, Finding, Listing
from bargain_hunter.scoring import combine, value_score


class GenericEvaluator:
    name = "generic"
    label = "Generic (price only)"

    def form_fields(self) -> list[FormField]:
        return [
            {"key": "reference_value", "label": "What a good one is worth ($)", "type": "number",
             "help": "Used for the value score. Defaults to the maximum delivered price."},
        ]

    def default_requirements(self) -> dict[str, Any]:
        return {}

    def quick(self, listing: Listing, search: SearchSpec, settings: dict[str, Any]) -> Evaluation | None:
        return None

    def wants_details(self, listing: Listing, search: SearchSpec) -> bool:
        return False

    def evaluate(self, listing: Listing, search: SearchSpec, settings: dict[str, Any]) -> Evaluation:
        delivered = float(listing.delivered_price) if listing.delivered_price is not None else None
        worth = float(search.requirements.get("reference_value") or search.max_delivered_price or 0)
        ev = Evaluation(decision="match" if listing.shipping_known else "review")
        if not listing.shipping_known:
            ev.flags.append("shipping cost not reported")
        ev.findings.append(Finding("delivered", "Delivered price", delivered, "seller"))
        ev.expected_value = worth or None
        ev.scores = {"value": value_score(delivered, worth) if delivered is not None and worth else 50.0,
                     "confidence": 80.0 if listing.shipping_known else 50.0}
        ev.max_offer = round(worth * 0.85, 2) if worth else None
        ev.headline = listing.title
        return combine(ev, settings, delivered=delivered, auction=listing.is_auction)
