//! Source-neutral data shapes passed between adapters, the engine, and evaluators.

use chrono::{DateTime, Utc};
use indexmap::IndexMap;
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const TIERS: [&str; 3] = ["exceptional", "strong", "review"];

pub fn tier_rank(tier: Option<&str>) -> u8 {
    match tier {
        Some("exceptional") => 3,
        Some("strong") => 2,
        Some("review") => 1,
        _ => 0,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Decision {
    Match,
    Review,
    Reject,
}

impl Decision {
    pub fn as_str(&self) -> &'static str {
        match self {
            Decision::Match => "match",
            Decision::Review => "review",
            Decision::Reject => "reject",
        }
    }
}

/// One marketplace listing, normalised by a source adapter.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Listing {
    pub source: String,
    pub source_item_id: String,
    pub title: String,
    pub url: String,
    pub price: Option<Decimal>,
    pub currency: String,
    pub shipping_cost: Option<Decimal>,
    pub shipping_known: bool,
    pub buying_options: Vec<String>,
    pub current_bid: Option<Decimal>,
    pub bid_count: Option<i64>,
    pub condition: Option<String>,
    pub condition_id: Option<String>,
    pub condition_description: Option<String>,
    pub description: Option<String>,
    pub aspects: IndexMap<String, Vec<String>>,
    pub category_ids: Vec<String>,
    pub image_url: Option<String>,
    pub image_urls: Vec<String>,
    pub seller_username: Option<String>,
    pub seller_feedback_pct: Option<Decimal>,
    pub seller_feedback_score: Option<i64>,
    pub location_country: Option<String>,
    pub location_postal: Option<String>,
    pub location_city: Option<String>,
    pub item_created_at: Option<DateTime<Utc>>,
    pub item_end_at: Option<DateTime<Utc>>,
    pub raw: Value,
    pub details_fetched: bool,
}

impl Default for Listing {
    fn default() -> Self {
        Self {
            source: "ebay".to_string(),
            source_item_id: String::new(),
            title: String::new(),
            url: String::new(),
            price: None,
            currency: "USD".to_string(),
            shipping_cost: None,
            shipping_known: false,
            buying_options: Vec::new(),
            current_bid: None,
            bid_count: None,
            condition: None,
            condition_id: None,
            condition_description: None,
            description: None,
            aspects: IndexMap::new(),
            category_ids: Vec::new(),
            image_url: None,
            image_urls: Vec::new(),
            seller_username: None,
            seller_feedback_pct: None,
            seller_feedback_score: None,
            location_country: None,
            location_postal: None,
            location_city: None,
            item_created_at: None,
            item_end_at: None,
            raw: Value::Object(serde_json::Map::new()),
            details_fetched: false,
        }
    }
}

impl Listing {
    pub fn is_auction(&self) -> bool {
        self.buying_options.iter().any(|o| o == "AUCTION")
            && !self.buying_options.iter().any(|o| o == "FIXED_PRICE")
    }

    /// The price a buyer pays today: the current bid for a pure auction.
    pub fn ask_price(&self) -> Option<Decimal> {
        if self.is_auction() && self.current_bid.is_some() {
            return self.current_bid;
        }
        self.price
    }

    /// Ask plus shipping. None when the price is unknown; shipping that the
    /// source did not report is treated as zero here and flagged separately
    /// through `shipping_known`.
    pub fn delivered_price(&self) -> Option<Decimal> {
        let ask = self.ask_price()?;
        Some(ask + self.shipping_cost.unwrap_or(Decimal::ZERO))
    }
}

/// One evaluator observation. `provenance` says where the fact came from:
/// verified (manufacturer catalog), seller (listing text/aspects), inferred
/// (heuristic or model), unknown.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Finding {
    pub key: String,
    pub label: String,
    pub value: Value,
    pub provenance: String,
    pub detail: String,
}

impl Finding {
    pub fn new(
        key: impl Into<String>,
        label: impl Into<String>,
        value: impl Into<Value>,
        provenance: impl Into<String>,
        detail: impl Into<String>,
    ) -> Self {
        Self {
            key: key.into(),
            label: label.into(),
            value: value.into(),
            provenance: provenance.into(),
            detail: detail.into(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ScoreFactor {
    pub key: String,
    pub label: String,
    pub score: i64,
    pub weight: f64,
    pub contribution: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Evaluation {
    pub decision: Decision,
    pub reject_reason: Option<String>,
    pub findings: Vec<Finding>,
    pub risks: Vec<String>,
    pub flags: Vec<String>,
    pub extra_costs: IndexMap<String, f64>,
    pub expected_value: Option<f64>,
    pub scores: IndexMap<String, f64>,
    pub score: Option<i64>,
    pub score_factors: Vec<ScoreFactor>,
    pub tier: Option<String>,
    pub max_offer: Option<f64>,
    pub headline: String,
    #[serde(skip_serializing)]
    pub needs_details: bool,
}

impl Evaluation {
    pub fn new(decision: Decision) -> Self {
        Self {
            decision,
            reject_reason: None,
            findings: Vec::new(),
            risks: Vec::new(),
            flags: Vec::new(),
            extra_costs: IndexMap::new(),
            expected_value: None,
            scores: IndexMap::new(),
            score: None,
            score_factors: Vec::new(),
            tier: None,
            max_offer: None,
            headline: String::new(),
            needs_details: false,
        }
    }

    pub fn reject(reason: impl Into<String>) -> Self {
        let mut ev = Self::new(Decision::Reject);
        ev.reject_reason = Some(reason.into());
        ev
    }

    pub fn finding(&self, key: &str) -> Option<&Finding> {
        self.findings.iter().find(|f| f.key == key)
    }
}
