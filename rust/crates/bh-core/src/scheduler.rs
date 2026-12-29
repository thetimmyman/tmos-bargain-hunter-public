//! Polling cadence under a daily API budget. Pure functions, so the maths is
//! testable without a database or a clock.

use std::collections::HashMap;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SearchCadence {
    pub id: i64,
    pub poll_interval_s: u64,
    pub priority: u8, // 1 high .. 3 low
    pub consecutive_errors: u32,
    pub quiet_runs: u32,
}

impl SearchCadence {
    pub fn new(id: i64, poll_interval_s: u64, priority: u8) -> Self {
        Self {
            id,
            poll_interval_s,
            priority,
            consecutive_errors: 0,
            quiet_runs: 0,
        }
    }
}

fn priority_weight(priority: u8) -> f64 {
    match priority {
        1 => 1.0,
        2 => 1.5,
        _ => 2.5,
    }
}

/// Per-search stretch factors (>= 1) so the configured cadences fit the budget.
/// High-priority searches are stretched least.
pub fn budget_scale(searches: &[SearchCadence], search_budget_per_day: f64) -> HashMap<i64, f64> {
    if searches.is_empty() || search_budget_per_day <= 0.0 {
        return searches.iter().map(|s| (s.id, 1.0)).collect();
    }
    let demand: f64 = searches
        .iter()
        .map(|s| 86400.0 / s.poll_interval_s as f64)
        .sum();
    if demand <= search_budget_per_day {
        return searches.iter().map(|s| (s.id, 1.0)).collect();
    }
    let mut lo = 0.0_f64;
    let mut hi = 1000.0_f64;
    for _ in 0..60 {
        let k = (lo + hi) / 2.0;
        let used: f64 = searches
            .iter()
            .map(|s| 86400.0 / s.poll_interval_s as f64 / (1.0 + k * priority_weight(s.priority)))
            .sum();
        if used > search_budget_per_day {
            lo = k;
        } else {
            hi = k;
        }
    }
    searches
        .iter()
        .map(|s| (s.id, 1.0 + hi * priority_weight(s.priority)))
        .collect()
}

/// > 1 when today's spending is ahead of the clock, so the budget lasts
/// > until the quota resets instead of running dry in the evening.
pub fn pace_factor(
    calls_today: u32,
    search_budget_per_day: f64,
    day_fraction_elapsed: f64,
) -> f64 {
    if search_budget_per_day <= 0.0 {
        return 1.0;
    }
    let spent = calls_today as f64 / search_budget_per_day;
    if spent >= 1.0 {
        return f64::INFINITY;
    }
    let ahead = spent - day_fraction_elapsed;
    if ahead <= 0.05 {
        return 1.0;
    }
    (1.0 + ahead * 6.0).min(4.0)
}

pub fn next_interval(
    s: &SearchCadence,
    scale: f64,
    pace: f64,
    adaptive: bool,
    backoff_max_s: u64,
    min_interval_s: u64,
) -> f64 {
    let mut interval = s.poll_interval_s.max(min_interval_s) as f64 * scale;
    if adaptive {
        interval *= pace;
        if s.priority == 3 && s.quiet_runs >= 6 {
            interval *= (1.0 + (s.quiet_runs - 5) as f64 * 0.25).min(4.0);
        }
    }
    if s.consecutive_errors > 0 {
        let exp = s.consecutive_errors.min(10);
        let mult = 2_f64.powi(exp as i32);
        interval = (interval.max(60.0) * mult).min(backoff_max_s as f64);
    }
    interval
}
