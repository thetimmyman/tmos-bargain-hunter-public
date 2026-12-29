//! Alert composition and threshold checks matching Python's notify.py.

use rust_decimal::prelude::ToPrimitive;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::models::{Decision, Evaluation, Finding, Listing, tier_rank};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AlertMessage {
    pub title: String,
    pub body: String,
    pub url: String,
    pub tier: Option<String>,
}

pub fn ntfy_priority(tier: Option<&str>) -> u8 {
    match tier {
        Some("exceptional") => 5,
        Some("strong") => 4,
        _ => 3,
    }
}

pub fn ntfy_tags(tier: Option<&str>) -> Vec<&'static str> {
    match tier {
        Some("exceptional") => vec!["rotating_light", "moneybag"],
        Some("strong") => vec!["moneybag"],
        Some("review") => vec!["mag"],
        _ => vec!["shopping_cart"],
    }
}

fn format_money(v: Option<f64>) -> String {
    match v {
        None => "?".to_string(),
        Some(n) => {
            let neg = n < 0.0;
            let abs = n.abs();
            let raw = format!("{abs:.2}");
            let (int_part, frac_part) = raw.split_once('.').unwrap_or((&raw, "00"));
            let mut with_commas = String::new();
            for (idx, ch) in int_part.chars().rev().enumerate() {
                if idx > 0 && idx % 3 == 0 {
                    with_commas.push(',');
                }
                with_commas.push(ch);
            }
            let int_fmt: String = with_commas.chars().rev().collect();
            if neg {
                format!("-${int_fmt}.{frac_part}")
            } else {
                format!("${int_fmt}.{frac_part}")
            }
        }
    }
}

fn prov_text(f: Option<&Finding>) -> String {
    let Some(f) = f else {
        return "unknown".to_string();
    };
    let val_str = match &f.value {
        Value::Null => return "unknown".to_string(),
        Value::String(s) if s.is_empty() => return "unknown".to_string(),
        Value::String(s) => s.clone(),
        other => other.to_string(),
    };
    format!("{val_str} ({})", f.provenance)
}

pub fn passes_threshold(ev: &Evaluation, min_tier: &str, min_score: i64) -> bool {
    if ev.decision == Decision::Reject || ev.tier.is_none() || min_tier == "none" {
        return false;
    }
    tier_rank(ev.tier.as_deref()) >= tier_rank(Some(min_tier))
        && ev.score.unwrap_or(0) >= min_score
}

pub fn compose(
    listing: &Listing,
    ev: &Evaluation,
    kind: &str,
    search_names: &[String],
    note: &str,
) -> AlertMessage {
    let tier = ev.tier.as_deref();
    let head = if ev.headline.is_empty() {
        listing.title.as_str()
    } else {
        ev.headline.as_str()
    };
    let prefix = match kind {
        "initial" => match tier {
            Some("exceptional") => "EXCEPTIONAL DEAL",
            Some("strong") => "DEAL FOUND",
            Some("review") => "REVIEW",
            _ => "DEAL",
        },
        "update" => "UPDATED",
        "price_drop" => "PRICE DROP",
        _ => "DEAL",
    };
    let title: String = format!("{prefix} — {head}").chars().take(180).collect();

    let mut lines = Vec::new();
    let ask = listing.ask_price().and_then(|d| d.to_f64());
    let delivered = listing.delivered_price().and_then(|d| d.to_f64());
    let ship = if !listing.shipping_known {
        "shipping ?".to_string()
    } else {
        format!(
            "{} ship",
            format_money(listing.shipping_cost.and_then(|d| d.to_f64()))
        )
    };
    let kind_label = if listing.is_auction() {
        "Auction"
    } else if listing.buying_options.iter().any(|o| o == "BEST_OFFER") {
        "Best Offer"
    } else {
        "Buy It Now"
    };
    lines.push(format!(
        "{} delivered ({} + {ship}) · {kind_label}",
        format_money(delivered),
        format_money(ask)
    ));

    let cpu = ev.finding("cpu_sku");
    let cores = ev.finding("cpu_cores");
    if cpu.is_some() || cores.is_some() {
        lines.push(format!("CPU: {} · {}", prov_text(cpu), prov_text(cores)));
    }
    let slots = ev.finding("ram_slots");
    let ram = ev.finding("ram_max");
    if slots.is_some() || ram.is_some() {
        lines.push(format!(
            "RAM: {} slots, max {}",
            prov_text(slots),
            prov_text(ram)
        ));
    }
    let defects: Vec<&Finding> = ev
        .findings
        .iter()
        .filter(|f| f.key.starts_with("defect_"))
        .collect();
    if defects.iter().any(|f| f.key == "defect_missing_ssd") {
        lines.push("SSD: not included".to_string());
    }
    if !defects.is_empty() {
        let joined = defects
            .iter()
            .take(6)
            .map(|f| f.label.to_lowercase())
            .collect::<Vec<_>>()
            .join(", ");
        lines.push(format!("Seller-reported: {joined}"));
    }

    let mut risk: Vec<String> = Vec::new();
    if let Some(func) = ev.finding("functionality") {
        let val = func
            .value
            .as_str()
            .map(ToString::to_string)
            .unwrap_or_else(|| func.value.to_string());
        risk.push(format!("functionality {val}"));
    }
    risk.extend(ev.risks.iter().cloned());
    risk.extend(ev.flags.iter().filter(|x| !x.is_empty()).cloned());
    if !risk.is_empty() {
        let joined = risk.into_iter().take(4).collect::<Vec<_>>().join("; ");
        lines.push(format!("Risk: {joined}"));
    }

    if let Some(score) = ev.score {
        let mo = match ev.max_offer {
            Some(m) => format!(" · max offer {} delivered", format_money(Some(m))),
            None => String::new(),
        };
        lines.push(format!("Score {score}/100{mo}"));
    }
    if listing.is_auction()
        && let Some(end_at) = listing.item_end_at {
            lines.push(format!(
                "Auction ends {} UTC · {} bids",
                end_at.format("%a %H:%M"),
                listing.bid_count.unwrap_or(0)
            ));
        }
    if !note.is_empty() {
        lines.push(note.to_string());
    }
    if !search_names.is_empty() {
        lines.push(format!("Search: {}", search_names.join(", ")));
    }
    lines.push(listing.url.clone());

    AlertMessage {
        title,
        body: lines.join("\n"),
        url: listing.url.clone(),
        tier: ev.tier.clone(),
    }
}
