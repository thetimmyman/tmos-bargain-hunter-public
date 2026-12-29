"""Transparent scoring: evaluators produce 0-100 sub-scores; weights and tier
thresholds come from settings. Every factor is returned for display."""

from __future__ import annotations

from typing import Any

from bargain_hunter.models import TIER_RANK, Evaluation

SUBSCORES = {
    "value": "Value",
    "compute": "Compute capability",
    "repair_risk": "Repair risk (higher is safer)",
    "cluster": "Cluster suitability",
    "confidence": "Listing confidence",
}


def clamp(x: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, x))


def value_score(delivered: float, worth: float) -> float:
    """100 at half of what it is worth or less, 0 at 120% or more."""
    if worth <= 0:
        return 0.0
    r = delivered / worth
    return clamp((1.2 - r) / 0.7 * 100)


def combine(ev: Evaluation, settings: dict[str, Any], *, delivered: float | None, auction: bool = False) -> Evaluation:
    sc = settings["scoring"]
    weights: dict[str, float] = sc["weights"]
    total_w = sum(w for k, w in weights.items() if k in ev.scores) or 1.0
    overall = sum(ev.scores[k] * w for k, w in weights.items() if k in ev.scores) / total_w
    ev.score = round(overall)
    ev.score_factors = [
        {"key": k, "label": SUBSCORES.get(k, k), "score": round(ev.scores[k]), "weight": weights.get(k, 0),
         "contribution": round(ev.scores[k] * weights.get(k, 0) / total_w, 1)}
        for k in ev.scores
    ]
    if ev.decision == "reject":
        ev.tier = None
        return ev
    tiers = sc["tiers"]
    cheap_enough = (
        delivered is not None
        and ev.expected_value is not None
        and ev.expected_value > 0
        and delivered <= ev.expected_value * sc["exceptional_max_price_ratio"]
    )
    if ev.decision == "match" and ev.score >= tiers["exceptional"] and cheap_enough:
        ev.tier = "exceptional"
    elif ev.decision == "match" and ev.score >= tiers["strong"]:
        ev.tier = "strong"
    elif ev.score >= tiers["review"] or ev.decision == "review":
        ev.tier = "review"
    else:
        ev.tier = None
    if auction and ev.tier:
        ceiling = sc.get("auction_max_tier") or "review"
        if ceiling not in TIER_RANK:
            ceiling = "review"
        if TIER_RANK[ev.tier] > TIER_RANK[ceiling]:
            bid = f"the ${delivered:g} bid" if delivered is not None else "the current bid"
            ev.flags.append(f"auction: {bid} is not the final price; capped at {ceiling}")
            ev.tier = ceiling
    return ev
