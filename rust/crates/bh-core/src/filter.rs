//! Evaluator contract, SearchSpec, SearchQuery, and the shared deterministic generic_filter.

use std::collections::{HashMap, HashSet};

use rust_decimal::prelude::*;
use rust_decimal::{Decimal, RoundingStrategy};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::models::{Evaluation, Listing};
use crate::settings::AppSettings;

/// A saved search as the engine sees it.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SearchSpec {
    pub id: i64,
    pub name: String,
    pub keywords: String,
    pub source: String,
    pub exclude_keywords: Vec<String>,
    pub category_ids: Vec<String>,
    pub listing_types: Vec<String>,
    pub condition_ids: Vec<String>,
    pub max_delivered_price: Option<Decimal>,
    pub item_location_country: Option<String>,
    pub seller_min_feedback_pct: Option<Decimal>,
    pub seller_min_feedback_score: Option<i64>,
    pub seller_exclude: Vec<String>,
    pub evaluator: String,
    pub requirements: Map<String, Value>,
    pub notify_channel_ids: Vec<i64>,
    pub notify_min_tier: String,
    pub notify_min_score: i64,
    pub price_drop_alert_pct: Decimal,
    pub poll_interval_s: u64,
    pub priority: u8,
}

impl Default for SearchSpec {
    fn default() -> Self {
        Self {
            id: 1,
            name: String::new(),
            keywords: String::new(),
            source: "ebay".to_string(),
            exclude_keywords: Vec::new(),
            category_ids: Vec::new(),
            listing_types: vec![
                "FIXED_PRICE".to_string(),
                "BEST_OFFER".to_string(),
                "AUCTION".to_string(),
            ],
            condition_ids: Vec::new(),
            max_delivered_price: None,
            item_location_country: None,
            seller_min_feedback_pct: None,
            seller_min_feedback_score: None,
            seller_exclude: Vec::new(),
            evaluator: "generic".to_string(),
            requirements: Map::new(),
            notify_channel_ids: Vec::new(),
            notify_min_tier: "strong".to_string(),
            notify_min_score: 0,
            price_drop_alert_pct: Decimal::from(10),
            poll_interval_s: 300,
            priority: 2,
        }
    }
}

impl SearchSpec {
    pub fn best_offer_headroom(&self) -> Decimal {
        if !self.listing_types.iter().any(|t| t == "BEST_OFFER") {
            return Decimal::ZERO;
        }
        let pct = match self.requirements.get("best_offer_headroom_pct") {
            Some(Value::Number(n)) => n
                .to_string()
                .parse::<Decimal>()
                .unwrap_or_else(|_| Decimal::from(20)),
            Some(Value::String(s)) => s.parse::<Decimal>().unwrap_or_else(|_| Decimal::from(20)),
            _ => Decimal::from(20),
        };
        pct / Decimal::from(100)
    }
}

/// What the engine asks a source for. Built from a saved search.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct SearchQuery {
    pub keywords: String,
    pub category_ids: Vec<String>,
    pub listing_types: Vec<String>,
    pub condition_ids: Vec<String>,
    pub max_price: Option<f64>,
    pub item_location_country: Option<String>,
    pub limit: usize,
    pub extra: HashMap<String, String>,
}

#[derive(Debug, Clone)]
pub struct SearchPage {
    pub listings: Vec<Listing>,
    pub total: Option<u64>,
    pub calls: u32,
}

pub fn build_query(search: &SearchSpec) -> SearchQuery {
    let cap = search.max_delivered_price.map(|max_p| {
        let raised = (max_p * (Decimal::ONE + search.best_offer_headroom()))
            .round_dp_with_strategy(2, RoundingStrategy::AwayFromZero);
        raised.to_f64().unwrap_or(0.0)
    });
    let mut extra = HashMap::new();
    if let Some(ref c) = search.item_location_country
        && !c.is_empty() {
            extra.insert("delivery_country".to_string(), c.clone());
        }
    SearchQuery {
        keywords: search.keywords.clone(),
        category_ids: search.category_ids.iter().take(1).cloned().collect(),
        listing_types: search.listing_types.clone(),
        condition_ids: search.condition_ids.clone(),
        max_price: cap,
        item_location_country: search.item_location_country.clone(),
        limit: 100,
        extra,
    }
}

pub trait Evaluator: Send + Sync {
    fn name(&self) -> &'static str;
    fn label(&self) -> &'static str;
    fn default_requirements(&self) -> Map<String, Value>;
    fn quick(
        &self,
        listing: &Listing,
        search: &SearchSpec,
        settings: &AppSettings,
    ) -> Option<Evaluation>;
    fn wants_details(&self, listing: &Listing, search: &SearchSpec) -> bool;
    fn evaluate(
        &self,
        listing: &Listing,
        search: &SearchSpec,
        settings: &AppSettings,
    ) -> Evaluation;
}

/// Exact equivalent of Python's `(?<![a-z0-9])<escaped>(?![a-z0-9])` on lowercase haystack.
pub fn word_in(needle: &str, hay_lower: &str) -> bool {
    let n = needle.trim().to_lowercase();
    if n.is_empty() {
        return false;
    }
    let bytes = hay_lower.as_bytes();
    let mut start = 0;
    while let Some(pos) = hay_lower[start..].find(&n) {
        let abs = start + pos;
        let end = abs + n.len();
        let prev_ok = if abs == 0 {
            true
        } else {
            let prev = bytes[abs - 1];
            !prev.is_ascii_lowercase() && !prev.is_ascii_digit()
        };
        let next_ok = if end >= bytes.len() {
            true
        } else {
            let next = bytes[end];
            !next.is_ascii_lowercase() && !next.is_ascii_digit()
        };
        if prev_ok && next_ok {
            return true;
        }
        // Advance by at least one char
        let next_char_len = hay_lower[abs..]
            .chars()
            .next()
            .map(char::len_utf8)
            .unwrap_or(1);
        start = abs + next_char_len;
    }
    false
}

/// Mandatory, source-neutral checks. Returns a reject reason or None.
pub fn generic_filter(listing: &Listing, search: &SearchSpec) -> Option<String> {
    let title = listing.title.to_lowercase();
    for word in &search.exclude_keywords {
        let trimmed = word.trim();
        if !trimmed.is_empty() && word_in(trimmed, &title) {
            return Some(format!("title contains excluded keyword '{trimmed}'"));
        }
    }
    if !search.category_ids.is_empty() && !listing.category_ids.is_empty() {
        let wanted: HashSet<&str> = search.category_ids.iter().map(String::as_str).collect();
        if !listing
            .category_ids
            .iter()
            .any(|c| wanted.contains(c.as_str()))
        {
            return Some("outside the search's categories".to_string());
        }
    }
    if !search.listing_types.is_empty() {
        let wanted: HashSet<&str> = search.listing_types.iter().map(String::as_str).collect();
        if !listing
            .buying_options
            .iter()
            .any(|o| wanted.contains(o.as_str()))
        {
            let got = if listing.buying_options.is_empty() {
                "unknown".to_string()
            } else {
                listing.buying_options.join("/")
            };
            return Some(format!("listing type {got} not wanted"));
        }
    }
    let delivered = listing.delivered_price();
    if let (Some(max_price), Some(deliv)) = (search.max_delivered_price, delivered) {
        let mut cap = max_price;
        let best_offer = listing.buying_options.iter().any(|o| o == "BEST_OFFER")
            && search.listing_types.iter().any(|t| t == "BEST_OFFER");
        if best_offer {
            cap = (cap * (Decimal::ONE + search.best_offer_headroom()))
                .round_dp_with_strategy(2, RoundingStrategy::MidpointAwayFromZero);
        }
        if deliv > cap {
            return Some(format!(
                "delivered ${:.2} exceeds ${:.2}",
                deliv.to_f64().unwrap_or(0.0),
                cap.to_f64().unwrap_or(0.0)
            ));
        }
    }
    if delivered.is_none() && !listing.is_auction() {
        return Some("no price".to_string());
    }
    if let (Some(min_fb), Some(fb)) = (search.seller_min_feedback_pct, listing.seller_feedback_pct)
        && fb < min_fb {
            return Some(format!("seller feedback {fb}% below {min_fb}%"));
        }
    if let (Some(min_sc), Some(sc)) = (
        search.seller_min_feedback_score,
        listing.seller_feedback_score,
    )
        && sc < min_sc {
            return Some(format!("seller feedback score {sc} below {min_sc}"));
        }
    if let Some(ref seller) = listing.seller_username {
        let seller_lc = seller.to_lowercase();
        if search
            .seller_exclude
            .iter()
            .any(|s| s.to_lowercase() == seller_lc)
        {
            return Some("seller excluded".to_string());
        }
    }
    if let (Some(want_c), Some(got_c)) = (
        search.item_location_country.as_deref(),
        listing.location_country.as_deref(),
    )
        && !want_c.is_empty() && !got_c.is_empty() && got_c != want_c {
            return Some(format!("located in {got_c}"));
        }
    None
}
