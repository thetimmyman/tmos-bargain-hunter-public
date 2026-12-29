//! Fallback evaluator for any category: price against the search's cap only.

use rust_decimal::prelude::ToPrimitive;
use serde_json::{Map, Value};

use crate::filter::{Evaluator, SearchSpec};
use crate::models::{Decision, Evaluation, Finding, Listing};
use crate::scoring::{combine, round_dp, value_score};
use crate::settings::AppSettings;

#[derive(Debug, Default, Clone)]
pub struct GenericEvaluator;

impl Evaluator for GenericEvaluator {
    fn name(&self) -> &'static str {
        "generic"
    }

    fn label(&self) -> &'static str {
        "Generic (price only)"
    }

    fn default_requirements(&self) -> Map<String, Value> {
        Map::new()
    }

    fn quick(
        &self,
        _listing: &Listing,
        _search: &SearchSpec,
        _settings: &AppSettings,
    ) -> Option<Evaluation> {
        None
    }

    fn wants_details(&self, _listing: &Listing, _search: &SearchSpec) -> bool {
        false
    }

    fn evaluate(
        &self,
        listing: &Listing,
        search: &SearchSpec,
        settings: &AppSettings,
    ) -> Evaluation {
        let delivered = listing.delivered_price().and_then(|d| d.to_f64());
        let ref_val = search
            .requirements
            .get("reference_value")
            .and_then(Value::as_f64)
            .filter(|&v| v != 0.0);
        let worth = ref_val
            .or_else(|| search.max_delivered_price.and_then(|d| d.to_f64()))
            .unwrap_or(0.0);

        let mut ev = Evaluation::new(if listing.shipping_known {
            Decision::Match
        } else {
            Decision::Review
        });
        if !listing.shipping_known {
            ev.flags.push("shipping cost not reported".to_string());
        }
        ev.findings.push(Finding::new(
            "delivered",
            "Delivered price",
            delivered.map(Value::from).unwrap_or(Value::Null),
            "seller",
            "",
        ));
        ev.expected_value = if worth != 0.0 { Some(worth) } else { None };
        let val_score = match delivered {
            Some(d) if worth != 0.0 => value_score(d, worth),
            _ => 50.0,
        };
        ev.scores.insert("value".to_string(), val_score);
        ev.scores.insert(
            "confidence".to_string(),
            if listing.shipping_known { 80.0 } else { 50.0 },
        );
        ev.max_offer = if worth != 0.0 {
            Some(round_dp(worth * 0.85, 2))
        } else {
            None
        };
        ev.headline = listing.title.clone();
        combine(ev, settings, delivered, listing.is_auction())
    }
}
