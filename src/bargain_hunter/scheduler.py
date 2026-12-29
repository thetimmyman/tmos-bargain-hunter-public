"""Polling cadence under a daily API budget. Pure functions, so the maths is
testable without a database or a clock."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SearchCadence:
    id: int
    poll_interval_s: int
    priority: int  # 1 high .. 3 low
    consecutive_errors: int = 0
    quiet_runs: int = 0  # recent consecutive polls that found nothing new


PRIORITY_WEIGHT = {1: 1.0, 2: 1.5, 3: 2.5}  # how readily a search gives up cadence under budget pressure


def budget_scale(searches: list[SearchCadence], search_budget_per_day: float) -> dict[int, float]:
    """Per-search stretch factors (>= 1) so the configured cadences fit the
    budget. High-priority searches are stretched least."""
    if not searches or search_budget_per_day <= 0:
        return {s.id: 1.0 for s in searches}
    demand = sum(86400 / s.poll_interval_s for s in searches)
    if demand <= search_budget_per_day:
        return {s.id: 1.0 for s in searches}
    # Find k so that sum(rate_i / (1 + k * w_i)) == budget (bisection).
    lo, hi = 0.0, 1000.0
    for _ in range(60):
        k = (lo + hi) / 2
        used = sum(86400 / s.poll_interval_s / (1 + k * PRIORITY_WEIGHT[s.priority]) for s in searches)
        lo, hi = (k, hi) if used > search_budget_per_day else (lo, k)
    return {s.id: 1 + hi * PRIORITY_WEIGHT[s.priority] for s in searches}


def pace_factor(calls_today: int, search_budget_per_day: float, day_fraction_elapsed: float) -> float:
    """> 1 when today's spending is ahead of the clock, so the budget lasts
    until the quota resets instead of running dry in the evening."""
    if search_budget_per_day <= 0:
        return 1.0
    spent = calls_today / search_budget_per_day
    if spent >= 1:
        return float("inf")
    ahead = spent - day_fraction_elapsed
    if ahead <= 0.05:
        return 1.0
    return min(4.0, 1 + ahead * 6)


def next_interval(s: SearchCadence, *, scale: float, pace: float, adaptive: bool, backoff_max_s: int,
                  min_interval_s: int = 60) -> float:
    interval = max(s.poll_interval_s, min_interval_s) * scale
    if adaptive:
        interval *= pace
        if s.priority == 3 and s.quiet_runs >= 6:
            interval *= min(4.0, 1 + (s.quiet_runs - 5) * 0.25)
    if s.consecutive_errors:
        interval = min(max(interval, 60) * 2 ** min(s.consecutive_errors, 10), backoff_max_s)
    return interval
