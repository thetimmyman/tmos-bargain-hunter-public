"""Synthetic listings for tests. Item IDs and URLs are made up."""

from __future__ import annotations

from decimal import Decimal
from itertools import count
from typing import Any

from bargain_hunter.evaluators.base import SearchSpec
from bargain_hunter.evaluators.hardware.evaluator import HardwareEvaluator
from bargain_hunter.models import Listing
from bargain_hunter.settings import DEFAULTS, deep_merge

_ids = count(900000000001)


def listing(title: str, price: float | None = 60, ship: float | None = 15, **kw: Any) -> Listing:
    n = next(_ids)
    base = dict(
        source="ebay", source_item_id=f"v1|{n}|0", title=title, url=f"https://example.invalid/itm/{n}",
        price=None if price is None else Decimal(str(price)),
        shipping_cost=None if ship is None else Decimal(str(ship)), shipping_known=ship is not None,
        buying_options=["FIXED_PRICE"], condition="For parts or not working", condition_id="7000",
        seller_feedback_pct=Decimal("99.5"), seller_feedback_score=1200, location_country="US",
    )
    base.update(kw)
    return Listing(**base)


def hw_search(**kw: Any) -> SearchSpec:
    ev = HardwareEvaluator()
    req = {**ev.default_requirements(), **kw.pop("requirements", {})}
    base = dict(id=1, name="High-Core Laptop Rescue — Under $100", keywords="ryzen", evaluator="hardware",
                max_delivered_price=Decimal("99.99"), listing_types=["FIXED_PRICE", "BEST_OFFER", "AUCTION"],
                item_location_country="US", requirements=req)
    base.update(kw)
    return SearchSpec(**base)


def settings(**over: Any) -> dict[str, Any]:
    return deep_merge(DEFAULTS, over)
