import math

from bargain_hunter.models import Evaluation
from bargain_hunter.scheduler import SearchCadence, budget_scale, next_interval, pace_factor
from bargain_hunter.scoring import combine, value_score

from helpers import settings

S = settings()


def test_value_score_bounds():
    assert value_score(50, 100) == 100
    assert value_score(120, 100) == 0
    assert 0 < value_score(85, 100) < 100


def _ev(decision="match", ev_worth=200.0, **scores):
    e = Evaluation(decision=decision, expected_value=ev_worth)
    e.scores = {"value": 90, "compute": 90, "repair_risk": 90, "cluster": 90, "confidence": 90, **scores}
    return e


def test_exceptional_needs_both_score_and_price_ratio():
    assert combine(_ev(), S, delivered=100).tier == "exceptional"
    assert combine(_ev(), S, delivered=190).tier == "strong"  # score high but not cheap enough


def test_review_decision_never_promoted_above_review():
    assert combine(_ev("review"), S, delivered=50).tier == "review"


def test_reject_has_no_tier_but_keeps_factors():
    e = combine(_ev("reject"), S, delivered=50)
    assert e.tier is None and len(e.score_factors) == 5


def test_weights_from_settings_are_applied():
    s = settings(scoring={"weights": {"value": 1, "compute": 0, "repair_risk": 0, "cluster": 0, "confidence": 0}})
    assert combine(_ev(value=20), s, delivered=50).score == 20


def test_budget_scale_fits_demand_and_favours_priority():
    searches = [SearchCadence(1, 60, 1), SearchCadence(2, 60, 3)]
    scale = budget_scale(searches, 1440)  # demand 2880/day
    used = sum(86400 / (s.poll_interval_s * scale[s.id]) for s in searches)
    assert abs(used - 1440) < 2
    assert scale[1] < scale[2]
    assert budget_scale(searches, 10000) == {1: 1.0, 2: 1.0}


def test_pace_factor():
    assert pace_factor(100, 1000, 0.5) == 1.0
    assert pace_factor(800, 1000, 0.25) > 1.0
    assert math.isinf(pace_factor(1000, 1000, 0.5))


def test_next_interval_backoff_and_quiet_stretch():
    base = SearchCadence(1, 120, 2)
    assert next_interval(base, scale=1, pace=1, adaptive=True, backoff_max_s=3600) == 120
    err = SearchCadence(1, 120, 2, consecutive_errors=3)
    assert next_interval(err, scale=1, pace=1, adaptive=True, backoff_max_s=3600) == 960
    big = SearchCadence(1, 120, 2, consecutive_errors=10)
    assert next_interval(big, scale=1, pace=1, adaptive=True, backoff_max_s=3600) == 3600
    quiet = SearchCadence(1, 600, 3, quiet_runs=9)
    assert next_interval(quiet, scale=1, pace=1, adaptive=True, backoff_max_s=3600) == 1200
    assert next_interval(quiet, scale=1, pace=1, adaptive=False, backoff_max_s=3600) == 600
