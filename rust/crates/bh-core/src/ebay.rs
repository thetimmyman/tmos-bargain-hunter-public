//! eBay Browse API response parsing, HTML-to-text sanitization, and filter builder.

use std::sync::OnceLock;

use chrono::{DateTime, Utc};
use fancy_regex::Regex as FancyRegex;
use indexmap::IndexMap;
use regex::Regex;
use rust_decimal::Decimal;
use serde_json::Value;

use crate::filter::SearchQuery;
use crate::models::Listing;

fn script_style_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| FancyRegex::new(r"(?is)<(script|style)[^>]*>.*?</\1>").unwrap())
}

fn block_break_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)<br\s*/?>|</p>|</div>|</li>").unwrap())
}

fn tag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"<[^>]+>").unwrap())
}

fn ws_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s+").unwrap())
}

fn unescape_html(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut chars = s.char_indices().peekable();
    while let Some((i, ch)) = chars.next() {
        if ch == '&'
            && let Some(semi_rel) = s[i..].find(';') {
                let entity = &s[i + 1..i + semi_rel];
                let decoded = match entity {
                    "amp" => Some("&".to_string()),
                    "lt" => Some("<".to_string()),
                    "gt" => Some(">".to_string()),
                    "quot" => Some("\"".to_string()),
                    "apos" | "#39" | "#x27" => Some("'".to_string()),
                    "nbsp" => Some("\u{00a0}".to_string()),
                    e if e.starts_with("#x") || e.starts_with("#X") => {
                        u32::from_str_radix(&e[2..], 16)
                            .ok()
                            .and_then(char::from_u32)
                            .map(|c| c.to_string())
                    }
                    e if e.starts_with('#') => e[1..]
                        .parse::<u32>()
                        .ok()
                        .and_then(char::from_u32)
                        .map(|c| c.to_string()),
                    _ => None,
                };
                if let Some(rep) = decoded {
                    out.push_str(&rep);
                    let end = i + semi_rel + 1;
                    while let Some(&(idx, _)) = chars.peek() {
                        if idx < end {
                            chars.next();
                        } else {
                            break;
                        }
                    }
                    continue;
                }
            }
        out.push(ch);
    }
    out
}

pub fn html_to_text(s: Option<&str>, limit: usize) -> Option<String> {
    let raw = s?;
    if raw.is_empty() {
        return None;
    }
    let no_scripts = script_style_re().replace_all(raw, " ");
    let with_breaks = block_break_re().replace_all(&no_scripts, "\n");
    let no_tags = tag_re().replace_all(&with_breaks, " ");
    let unescaped = unescape_html(&no_tags);
    let lines: Vec<String> = unescaped
        .lines()
        .map(|ln| ws_re().replace_all(ln, " ").trim().to_string())
        .filter(|ln| !ln.is_empty())
        .collect();
    let joined = lines.join("\n");
    Some(joined.chars().take(limit).collect())
}

pub fn build_filter(q: &SearchQuery) -> String {
    let mut parts = Vec::new();
    if let Some(max_p) = q.max_price {
        parts.push(format!("price:[..{max_p:.2}]"));
        parts.push("priceCurrency:USD".to_string());
    }
    if !q.listing_types.is_empty() {
        parts.push(format!("buyingOptions:{{{}}}", q.listing_types.join("|")));
    }
    if !q.condition_ids.is_empty() {
        parts.push(format!("conditionIds:{{{}}}", q.condition_ids.join("|")));
    }
    if let Some(ref country) = q.item_location_country
        && !country.is_empty() {
            parts.push(format!("itemLocationCountry:{country}"));
        }
    if let Some(delivery) = q.extra.get("delivery_country")
        && !delivery.is_empty() {
            parts.push(format!("deliveryCountry:{delivery}"));
        }
    parts.join(",")
}

fn parse_dec(v: Option<&Value>) -> Option<Decimal> {
    let val = v?;
    match val {
        Value::String(s) => s.parse::<Decimal>().ok(),
        Value::Number(n) => n.to_string().parse::<Decimal>().ok(),
        _ => None,
    }
}

fn parse_ts(v: Option<&Value>) -> Option<DateTime<Utc>> {
    let s = v?.as_str()?;
    if s.is_empty() {
        return None;
    }
    DateTime::parse_from_rfc3339(s)
        .ok()
        .map(|dt| dt.with_timezone(&Utc))
}

fn parse_shipping(s: &Value) -> (Option<Decimal>, bool) {
    let mut best: Option<Decimal> = None;
    if let Some(opts) = s.get("shippingOptions").and_then(Value::as_array) {
        for opt in opts {
            let cost = parse_dec(opt.get("shippingCost").and_then(|c| c.get("value")));
            if let Some(c) = cost {
                best = Some(match best {
                    Some(b) => b.min(c),
                    None => c,
                });
            }
        }
    }
    (best, best.is_some())
}

pub fn parse_summary(s: &Value) -> Listing {
    let seller = s.get("seller");
    let loc = s.get("itemLocation");
    let (ship, known) = parse_shipping(s);

    let mut images = Vec::new();
    if let Some(url) = s
        .get("image")
        .and_then(|i| i.get("imageUrl"))
        .and_then(Value::as_str)
        && !url.is_empty() {
            images.push(url.to_string());
        }
    if let Some(add) = s.get("additionalImages").and_then(Value::as_array) {
        for img in add {
            if let Some(url) = img.get("imageUrl").and_then(Value::as_str)
                && !url.is_empty() {
                    images.push(url.to_string());
                }
        }
    }

    let url = s
        .get("itemWebUrl")
        .and_then(Value::as_str)
        .filter(|u| !u.is_empty())
        .or_else(|| {
            s.get("itemAffiliateWebUrl")
                .and_then(Value::as_str)
                .filter(|u| !u.is_empty())
        })
        .unwrap_or("")
        .to_string();

    let buying_options = s
        .get("buyingOptions")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_default();

    let category_ids = s
        .get("categories")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|c| c.get("categoryId").and_then(Value::as_str))
                .filter(|id| !id.is_empty())
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_default();

    Listing {
        source: "ebay".to_string(),
        source_item_id: s
            .get("itemId")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        title: s
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        url,
        price: parse_dec(s.get("price").and_then(|p| p.get("value"))),
        currency: s
            .get("price")
            .and_then(|p| p.get("currency"))
            .and_then(Value::as_str)
            .unwrap_or("USD")
            .to_string(),
        shipping_cost: ship,
        shipping_known: known,
        buying_options,
        current_bid: parse_dec(s.get("currentBidPrice").and_then(|p| p.get("value"))),
        bid_count: s.get("bidCount").and_then(Value::as_i64),
        condition: s.get("condition").and_then(Value::as_str).map(String::from),
        condition_id: s
            .get("conditionId")
            .and_then(Value::as_str)
            .map(String::from),
        condition_description: None,
        description: s
            .get("shortDescription")
            .and_then(Value::as_str)
            .map(String::from),
        aspects: IndexMap::new(),
        category_ids,
        image_url: images.first().cloned(),
        image_urls: images,
        seller_username: seller
            .and_then(|v| v.get("username"))
            .and_then(Value::as_str)
            .map(String::from),
        seller_feedback_pct: parse_dec(seller.and_then(|v| v.get("feedbackPercentage"))),
        seller_feedback_score: seller
            .and_then(|v| v.get("feedbackScore"))
            .and_then(Value::as_i64),
        location_country: loc
            .and_then(|v| v.get("country"))
            .and_then(Value::as_str)
            .map(String::from),
        location_postal: loc
            .and_then(|v| v.get("postalCode"))
            .and_then(Value::as_str)
            .map(String::from),
        location_city: loc
            .and_then(|v| v.get("city"))
            .and_then(Value::as_str)
            .map(String::from),
        item_created_at: parse_ts(s.get("itemCreationDate")),
        item_end_at: parse_ts(s.get("itemEndDate")),
        raw: s.clone(),
        details_fetched: false,
    }
}

/// Merge a getItem response into a summary-derived listing.
pub fn apply_item_detail(mut base: Listing, item: &Value) -> Listing {
    let detail = parse_summary(item);
    let mut aspects: IndexMap<String, Vec<String>> = IndexMap::new();
    if let Some(arr) = item.get("localizedAspects").and_then(Value::as_array) {
        for a in arr {
            if let (Some(name), Some(val)) = (
                a.get("name").and_then(Value::as_str),
                a.get("value").and_then(Value::as_str),
            )
                && !name.is_empty() && !val.is_empty() {
                    aspects
                        .entry(name.to_string())
                        .or_default()
                        .push(val.to_string());
                }
        }
    }
    let html_desc = html_to_text(item.get("description").and_then(Value::as_str), 8000);
    let short_desc = item
        .get("shortDescription")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
        .map(String::from);
    if let Some(d) = html_desc.or(short_desc) {
        base.description = Some(d);
    }
    if let Some(cd) = item
        .get("conditionDescription")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
    {
        base.condition_description = Some(cd.to_string());
    }
    if !aspects.is_empty() {
        base.aspects = aspects;
    }
    if !detail.image_urls.is_empty() {
        base.image_urls = detail.image_urls;
        base.image_url = detail.image_url;
    }
    if detail.shipping_known {
        base.shipping_cost = detail.shipping_cost;
        base.shipping_known = true;
    }
    if detail.price.is_some() {
        base.price = detail.price;
    }
    if detail.item_end_at.is_some() {
        base.item_end_at = detail.item_end_at;
    }
    base.details_fetched = true;
    base
}
