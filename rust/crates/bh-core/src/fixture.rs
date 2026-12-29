//! Offline fixture ingestion matching Python's FixtureSource.

use std::collections::HashSet;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use chrono::{DateTime, Duration, Utc};
use regex::Regex;
use rust_decimal::prelude::ToPrimitive;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

use crate::ebay::{apply_item_detail, parse_summary};
use crate::filter::{SearchPage, SearchQuery};
use crate::models::Listing;

fn paren_group_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\(([^)]*)\)").unwrap())
}

/// Browse semantics, simplified: every bare word must appear; a
/// parenthesised comma list needs any one of its terms.
pub fn keyword_match(keywords: &str, title: &str) -> bool {
    let t = title.to_lowercase();
    for cap in paren_group_re().captures_iter(keywords) {
        let group = &cap[1];
        let matched = group
            .split(',')
            .map(str::trim)
            .filter(|term| !term.is_empty())
            .any(|term| t.contains(&term.to_lowercase()));
        if !matched {
            return false;
        }
    }
    let rest = paren_group_re().replace_all(keywords, " ");
    rest.split_whitespace()
        .all(|w| t.contains(&w.to_lowercase()))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FixtureEntry {
    pub summary: Value,
    #[serde(default)]
    pub detail: Option<Value>,
    #[serde(default)]
    pub age_minutes: Option<i64>,
    #[serde(default)]
    pub ends_in_hours: Option<i64>,
    #[serde(default)]
    pub ended: bool,
}

#[derive(Debug, Clone)]
pub struct FixtureReader {
    pub path: PathBuf,
    pub name: String,
}

impl FixtureReader {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self {
            path: path.into(),
            name: "ebay".to_string(),
        }
    }

    pub fn configured(&self) -> bool {
        self.path.exists()
    }

    pub fn load_entries(&self) -> Result<Vec<FixtureEntry>, std::io::Error> {
        let text = std::fs::read_to_string(&self.path)?;
        parse_fixture_json(&text)
            .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))
    }

    pub fn load_all_listings(&self, with_details: bool) -> Result<Vec<Listing>, std::io::Error> {
        let entries = self.load_entries()?;
        Ok(entries
            .into_iter()
            .filter(|e| !e.ended)
            .map(|e| entry_to_listing(&e, with_details))
            .collect())
    }

    pub fn search_sync(&self, query: &SearchQuery) -> Result<SearchPage, std::io::Error> {
        let entries = self.load_entries()?;
        let mut out = Vec::new();
        for it in entries {
            if it.ended {
                continue;
            }
            let l = parse_summary(&it.summary);
            if !keyword_match(&query.keywords, &l.title) {
                continue;
            }
            if !query.category_ids.is_empty() {
                let wanted: HashSet<&str> = query.category_ids.iter().map(String::as_str).collect();
                if !l.category_ids.iter().any(|c| wanted.contains(c.as_str())) {
                    continue;
                }
            }
            if let (Some(max_p), Some(price)) = (query.max_price, l.price)
                && price.to_f64().unwrap_or(0.0) > max_p {
                    continue;
                }
            if !query.listing_types.is_empty() {
                let wanted: HashSet<&str> =
                    query.listing_types.iter().map(String::as_str).collect();
                if !l.buying_options.iter().any(|o| wanted.contains(o.as_str())) {
                    continue;
                }
            }
            if !query.condition_ids.is_empty() {
                let cid = l.condition_id.as_deref().unwrap_or("");
                if !query.condition_ids.iter().any(|c| c == cid) {
                    continue;
                }
            }
            out.push(l);
        }
        out.sort_by(|a, b| {
            let ta = a.item_created_at.unwrap_or(DateTime::<Utc>::MIN_UTC);
            let tb = b.item_created_at.unwrap_or(DateTime::<Utc>::MIN_UTC);
            tb.cmp(&ta)
        });
        let total = out.len() as u64;
        if query.limit > 0 && out.len() > query.limit {
            out.truncate(query.limit);
        }
        Ok(SearchPage {
            listings: out,
            total: Some(total),
            calls: 1,
        })
    }

    pub fn get_details_sync(
        &self,
        items: &[Listing],
    ) -> Result<(Vec<Listing>, u32), std::io::Error> {
        let entries = self.load_entries()?;
        let mut out = Vec::new();
        for l in items {
            if let Some(it) = entries.iter().find(|e| {
                !e.ended
                    && e.summary.get("itemId").and_then(Value::as_str)
                        == Some(l.source_item_id.as_str())
            }) {
                let merged = merge_summary_detail(&it.summary, it.detail.as_ref());
                out.push(apply_item_detail(l.clone(), &merged));
            }
        }
        Ok((out, items.len() as u32))
    }

    pub fn refresh_sync(&self, source_item_id: &str) -> Result<(Option<Listing>, u32), std::io::Error> {
        let entries = self.load_entries()?;
        let found = entries.into_iter().find(|e| {
            !e.ended
                && e.summary.get("itemId").and_then(Value::as_str) == Some(source_item_id)
        });
        Ok((found.map(|e| parse_summary(&e.summary)), 1))
    }
}

pub fn parse_fixture_json(json_text: &str) -> Result<Vec<FixtureEntry>, serde_json::Error> {
    let mut entries: Vec<FixtureEntry> = serde_json::from_str(json_text)?;
    let now = Utc::now();
    for it in &mut entries {
        if let Value::Object(ref mut s) = it.summary {
            if let Some(mins) = it.age_minutes
                && !s.contains_key("itemCreationDate") {
                    let ts = (now - Duration::minutes(mins)).to_rfc3339();
                    s.insert("itemCreationDate".to_string(), Value::String(ts));
                }
            if let Some(hours) = it.ends_in_hours
                && !s.contains_key("itemEndDate") {
                    let ts = (now + Duration::hours(hours)).to_rfc3339();
                    s.insert("itemEndDate".to_string(), Value::String(ts));
                }
        }
    }
    Ok(entries)
}

pub fn merge_summary_detail(summary: &Value, detail: Option<&Value>) -> Value {
    let mut map: Map<String, Value> = summary.as_object().cloned().unwrap_or_default();
    if let Some(Value::Object(d)) = detail {
        for (k, v) in d {
            map.insert(k.clone(), v.clone());
        }
    }
    Value::Object(map)
}

pub fn entry_to_listing(entry: &FixtureEntry, with_details: bool) -> Listing {
    let base = parse_summary(&entry.summary);
    if with_details {
        let merged = merge_summary_detail(&entry.summary, entry.detail.as_ref());
        apply_item_detail(base, &merged)
    } else {
        base
    }
}

pub fn load_fixture_file(path: &Path) -> Result<Vec<FixtureEntry>, std::io::Error> {
    FixtureReader::new(path).load_entries()
}
