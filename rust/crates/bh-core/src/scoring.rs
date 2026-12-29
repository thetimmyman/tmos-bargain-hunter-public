//! Transparent scoring: evaluators produce 0-100 sub-scores; weights and tier
//! thresholds come from settings. Every factor is returned for display.

use crate::models::{Decision, Evaluation, ScoreFactor, tier_rank};
use crate::settings::AppSettings;

pub fn subscore_label(key: &str) -> &str {
    match key {
        "value" => "Value",
        "compute" => "Compute capability",
        "repair_risk" => "Repair risk (higher is safer)",
        "cluster" => "Cluster suitability",
        "confidence" => "Listing confidence",
        other => other,
    }
}

pub fn clamp(x: f64, lo: f64, hi: f64) -> f64 {
    x.clamp(lo, hi)
}

/// Python-compatible half-to-even rounding to nearest integer.
pub fn round_i64(x: f64) -> i64 {
    x.round_ties_even() as i64
}

/// Python-compatible half-to-even rounding to `ndigits` decimal places.
pub fn round_dp(x: f64, ndigits: u32) -> f64 {
    let factor = 10_f64.powi(ndigits as i32);
    (x * factor).round_ties_even() / factor
}

/// Format float like Python's `{:g}` for clean numbers (e.g. 9.99 -> "9.99", 50.0 -> "50").
pub fn format_g(x: f64) -> String {
    if x.fract() == 0.0 && x.abs() < 1e15 {
        format!("{}", x as i64)
    } else {
        let s = format!("{x:.6}");
        let s = s.trim_end_matches('0').trim_end_matches('.');
        s.to_string()
    }
}

/// 100 at half of what it is worth or less, 0 at 120% or more.
pub fn value_score(delivered: f64, worth: f64) -> f64 {
    if worth <= 0.0 {
        return 0.0;
    }
    let r = delivered / worth;
    clamp((1.2 - r) / 0.7 * 100.0, 0.0, 100.0)
}

pub fn combine(
    mut ev: Evaluation,
    settings: &AppSettings,
    delivered: Option<f64>,
    auction: bool,
) -> Evaluation {
    let sc = &settings.scoring;
    let weights = &sc.weights;
    let sum_w: f64 = weights
        .iter()
        .filter(|(k, _)| ev.scores.contains_key(*k))
        .map(|(_, w)| *w)
        .sum();
    let total_w = if sum_w == 0.0 { 1.0 } else { sum_w };

    let overall: f64 = weights
        .iter()
        .filter_map(|(k, w)| ev.scores.get(k).map(|s| s * w))
        .sum::<f64>()
        / total_w;

    ev.score = Some(round_i64(overall));
    ev.score_factors = ev
        .scores
        .iter()
        .map(|(k, score)| {
            let w = weights.get(k).copied().unwrap_or(0.0);
            ScoreFactor {
                key: k.clone(),
                label: subscore_label(k).to_string(),
                score: round_i64(*score),
                weight: w,
                contribution: round_dp(score * w / total_w, 1),
            }
        })
        .collect();

    if ev.decision == Decision::Reject {
        ev.tier = None;
        return ev;
    }

    let tiers = &sc.tiers;
    let score_val = ev.score.unwrap_or(0);
    let cheap_enough = delivered.is_some()
        && ev.expected_value.is_some_and(|v| v > 0.0)
        && delivered.unwrap() <= ev.expected_value.unwrap() * sc.exceptional_max_price_ratio;

    if ev.decision == Decision::Match && score_val >= tiers.exceptional && cheap_enough {
        ev.tier = Some("exceptional".to_string());
    } else if ev.decision == Decision::Match && score_val >= tiers.strong {
        ev.tier = Some("strong".to_string());
    } else if score_val >= tiers.review || ev.decision == Decision::Review {
        ev.tier = Some("review".to_string());
    } else {
        ev.tier = None;
    }

    if auction
        && let Some(ref cur_tier) = ev.tier {
            let ceiling = match sc.auction_max_tier.as_deref() {
                Some("exceptional") => "exceptional",
                Some("strong") => "strong",
                Some("review") => "review",
                Some("none") => "none",
                _ => "review",
            };
            if tier_rank(Some(cur_tier.as_str())) > tier_rank(Some(ceiling)) {
                let bid = match delivered {
                    Some(d) => format!("the ${} bid", format_g(d)),
                    None => "the current bid".to_string(),
                };
                ev.flags.push(format!(
                    "auction: {bid} is not the final price; capped at {ceiling}"
                ));
                ev.tier = Some(ceiling.to_string());
            }
        }

    ev
}
