//! Persistence trait with an offline InMemoryStore and a PostgresStore skeleton.

use std::collections::{HashMap, HashSet};
use std::sync::RwLock;

use async_trait::async_trait;
use bh_core::filter::SearchSpec;
use bh_core::models::{Decision, Evaluation, Listing};
use bh_core::notify::AlertMessage;
use bh_core::settings::AppSettings;
use chrono::{DateTime, Utc};
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("store error: {0}")]
    Backend(String),
}

#[derive(Debug, Clone)]
pub struct Upserted {
    pub id: i64,
    pub revision: i64,
    pub is_new: bool,
    pub price_change: Option<Decimal>,
}

#[derive(Debug, Clone)]
pub struct MatchState {
    pub evaluated_revision: i64,
    pub decision: Decision,
    pub tier: Option<String>,
    pub score: Option<i64>,
    pub evaluation: Evaluation,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FeedItem {
    pub listing_id: i64,
    pub source_item_id: String,
    pub title: String,
    pub url: String,
    pub delivered_price: Option<Decimal>,
    pub buying_options: Vec<String>,
    pub search_id: i64,
    pub search_name: String,
    pub decision: Decision,
    pub tier: Option<String>,
    pub score: Option<i64>,
    pub reject_reason: Option<String>,
    pub headline: String,
    pub expected_value: Option<f64>,
    pub max_offer: Option<f64>,
    pub hidden: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NotificationRecord {
    pub id: i64,
    pub dedupe_key: String,
    pub search_id: Option<i64>,
    pub listing_id: Option<i64>,
    pub kind: String,
    pub message: AlertMessage,
    pub channel_ids: Vec<i64>,
    pub status: String,
    pub created_at: DateTime<Utc>,
}

#[async_trait]
pub trait Store: Send + Sync {
    async fn load_settings(&self) -> Result<AppSettings, StoreError>;
    async fn list_searches(&self) -> Result<Vec<SearchSpec>, StoreError>;
    async fn add_api_calls(&self, source: &str, calls: u32) -> Result<(), StoreError>;
    async fn calls_today(&self, source: &str) -> Result<u32, StoreError>;
    async fn upsert_listing(
        &self,
        listing: &Listing,
        store_seller: bool,
    ) -> Result<Upserted, StoreError>;
    async fn hydrate_details(
        &self,
        listing_id: i64,
        listing: &mut Listing,
    ) -> Result<(), StoreError>;
    async fn mark_ended(&self, listing_id: i64) -> Result<(), StoreError>;
    async fn match_state(
        &self,
        search_id: i64,
        listing_id: i64,
    ) -> Result<Option<MatchState>, StoreError>;
    async fn record_evaluation(
        &self,
        search_id: i64,
        listing_id: i64,
        revision: i64,
        ev: &Evaluation,
    ) -> Result<(), StoreError>;
    async fn is_hidden(&self, listing_id: i64) -> Result<bool, StoreError>;
    async fn set_hidden(&self, listing_id: i64, hidden: bool) -> Result<(), StoreError>;
    async fn has_initial_notification(&self, listing_id: i64) -> Result<bool, StoreError>;
    async fn claim_notification(
        &self,
        dedupe_key: &str,
        search_id: Option<i64>,
        listing_id: Option<i64>,
        kind: &str,
        msg: &AlertMessage,
        channel_ids: &[i64],
    ) -> Result<Option<NotificationRecord>, StoreError>;
    async fn mark_notification_sent(&self, notification_id: i64) -> Result<(), StoreError>;
    async fn heartbeat(&self, worker_name: &str) -> Result<(), StoreError>;
    async fn last_heartbeat(&self, worker_name: &str) -> Result<Option<DateTime<Utc>>, StoreError>;
    async fn feed(&self, show: &str) -> Result<Vec<FeedItem>, StoreError>;
}

#[derive(Debug, Clone)]
struct StoredListing {
    id: i64,
    revision: i64,
    ended: bool,
    listing: Listing,
}

#[derive(Default)]
struct MemState {
    next_listing_id: i64,
    next_notification_id: i64,
    settings: AppSettings,
    searches: Vec<SearchSpec>,
    api_calls: HashMap<String, u32>,
    listings_by_key: HashMap<(String, String), i64>,
    listings: HashMap<i64, StoredListing>,
    matches: HashMap<(i64, i64), MatchState>,
    hidden: HashSet<i64>,
    notifications_by_key: HashMap<String, NotificationRecord>,
    heartbeats: HashMap<String, DateTime<Utc>>,
}

/// Thread-safe in-memory store for offline execution, demos, and unit/integration tests.
pub struct InMemoryStore {
    inner: RwLock<MemState>,
}

impl Default for InMemoryStore {
    fn default() -> Self {
        Self::new(AppSettings::default(), Vec::new())
    }
}

impl InMemoryStore {
    pub fn new(settings: AppSettings, searches: Vec<SearchSpec>) -> Self {
        Self {
            inner: RwLock::new(MemState {
                next_listing_id: 1,
                next_notification_id: 1,
                settings,
                searches,
                ..MemState::default()
            }),
        }
    }

    pub fn notifications(&self) -> Vec<NotificationRecord> {
        let g = self.inner.read().unwrap();
        let mut out: Vec<_> = g.notifications_by_key.values().cloned().collect();
        out.sort_by_key(|n| n.id);
        out
    }
}

#[async_trait]
impl Store for InMemoryStore {
    async fn load_settings(&self) -> Result<AppSettings, StoreError> {
        Ok(self.inner.read().unwrap().settings.clone())
    }

    async fn list_searches(&self) -> Result<Vec<SearchSpec>, StoreError> {
        Ok(self.inner.read().unwrap().searches.clone())
    }

    async fn add_api_calls(&self, source: &str, calls: u32) -> Result<(), StoreError> {
        let mut g = self.inner.write().unwrap();
        *g.api_calls.entry(source.to_string()).or_insert(0) += calls;
        Ok(())
    }

    async fn calls_today(&self, source: &str) -> Result<u32, StoreError> {
        let g = self.inner.read().unwrap();
        Ok(g.api_calls.get(source).copied().unwrap_or(0))
    }

    async fn upsert_listing(
        &self,
        listing: &Listing,
        store_seller: bool,
    ) -> Result<Upserted, StoreError> {
        let mut g = self.inner.write().unwrap();
        let key = (listing.source.clone(), listing.source_item_id.clone());
        let mut clean = listing.clone();
        if !store_seller {
            clean.seller_username = None;
        }
        if let Some(&id) = g.listings_by_key.get(&key) {
            let entry = g.listings.get_mut(&id).unwrap();
            let old_deliv = entry.listing.delivered_price();
            let new_deliv = clean.delivered_price();
            let price_change = match (old_deliv, new_deliv) {
                (Some(o), Some(n)) if o != n => Some(n - o),
                _ => None,
            };
            let details_changed = clean.details_fetched && !entry.listing.details_fetched;
            if price_change.is_some() || details_changed {
                entry.revision += 1;
            }
            entry.listing = clean;
            Ok(Upserted {
                id,
                revision: entry.revision,
                is_new: false,
                price_change,
            })
        } else {
            let id = g.next_listing_id;
            g.next_listing_id += 1;
            g.listings_by_key.insert(key, id);
            g.listings.insert(
                id,
                StoredListing {
                    id,
                    revision: 1,
                    ended: false,
                    listing: clean,
                },
            );
            Ok(Upserted {
                id,
                revision: 1,
                is_new: true,
                price_change: None,
            })
        }
    }

    async fn hydrate_details(
        &self,
        listing_id: i64,
        listing: &mut Listing,
    ) -> Result<(), StoreError> {
        let g = self.inner.read().unwrap();
        if let Some(stored) = g.listings.get(&listing_id)
            && stored.listing.details_fetched && !listing.details_fetched {
                listing.description = stored.listing.description.clone();
                listing.condition_description = stored.listing.condition_description.clone();
                listing.aspects = stored.listing.aspects.clone();
                listing.details_fetched = true;
            }
        Ok(())
    }

    async fn mark_ended(&self, listing_id: i64) -> Result<(), StoreError> {
        let mut g = self.inner.write().unwrap();
        if let Some(stored) = g.listings.get_mut(&listing_id) {
            stored.ended = true;
        }
        Ok(())
    }

    async fn match_state(
        &self,
        search_id: i64,
        listing_id: i64,
    ) -> Result<Option<MatchState>, StoreError> {
        let g = self.inner.read().unwrap();
        Ok(g.matches.get(&(search_id, listing_id)).cloned())
    }

    async fn record_evaluation(
        &self,
        search_id: i64,
        listing_id: i64,
        revision: i64,
        ev: &Evaluation,
    ) -> Result<(), StoreError> {
        let mut g = self.inner.write().unwrap();
        g.matches.insert(
            (search_id, listing_id),
            MatchState {
                evaluated_revision: revision,
                decision: ev.decision,
                tier: ev.tier.clone(),
                score: ev.score,
                evaluation: ev.clone(),
            },
        );
        Ok(())
    }

    async fn is_hidden(&self, listing_id: i64) -> Result<bool, StoreError> {
        Ok(self.inner.read().unwrap().hidden.contains(&listing_id))
    }

    async fn set_hidden(&self, listing_id: i64, hidden: bool) -> Result<(), StoreError> {
        let mut g = self.inner.write().unwrap();
        if hidden {
            g.hidden.insert(listing_id);
        } else {
            g.hidden.remove(&listing_id);
        }
        Ok(())
    }

    async fn has_initial_notification(&self, listing_id: i64) -> Result<bool, StoreError> {
        let g = self.inner.read().unwrap();
        Ok(g.notifications_by_key.values().any(|n| {
            n.listing_id == Some(listing_id)
                && (n.kind == "initial" || n.kind == "price_drop")
        }))
    }

    async fn claim_notification(
        &self,
        dedupe_key: &str,
        search_id: Option<i64>,
        listing_id: Option<i64>,
        kind: &str,
        msg: &AlertMessage,
        channel_ids: &[i64],
    ) -> Result<Option<NotificationRecord>, StoreError> {
        let mut g = self.inner.write().unwrap();
        if g.notifications_by_key.contains_key(dedupe_key) {
            return Ok(None);
        }
        let id = g.next_notification_id;
        g.next_notification_id += 1;
        let rec = NotificationRecord {
            id,
            dedupe_key: dedupe_key.to_string(),
            search_id,
            listing_id,
            kind: kind.to_string(),
            message: msg.clone(),
            channel_ids: channel_ids.to_vec(),
            status: if channel_ids.is_empty() {
                "dashboard_only".to_string()
            } else {
                "pending".to_string()
            },
            created_at: Utc::now(),
        };
        g.notifications_by_key
            .insert(dedupe_key.to_string(), rec.clone());
        Ok(Some(rec))
    }

    async fn mark_notification_sent(&self, notification_id: i64) -> Result<(), StoreError> {
        let mut g = self.inner.write().unwrap();
        for rec in g.notifications_by_key.values_mut() {
            if rec.id == notification_id {
                rec.status = "sent".to_string();
                break;
            }
        }
        Ok(())
    }

    async fn heartbeat(&self, worker_name: &str) -> Result<(), StoreError> {
        let mut g = self.inner.write().unwrap();
        g.heartbeats.insert(worker_name.to_string(), Utc::now());
        Ok(())
    }

    async fn last_heartbeat(&self, worker_name: &str) -> Result<Option<DateTime<Utc>>, StoreError> {
        let g = self.inner.read().unwrap();
        Ok(g.heartbeats.get(worker_name).copied())
    }

    async fn feed(&self, show: &str) -> Result<Vec<FeedItem>, StoreError> {
        let g = self.inner.read().unwrap();
        let search_names: HashMap<i64, String> = g
            .searches
            .iter()
            .map(|s| (s.id, s.name.clone()))
            .collect();
        let mut items = Vec::new();
        for ((search_id, listing_id), ms) in &g.matches {
            let Some(stored) = g.listings.get(listing_id) else {
                continue;
            };
            if stored.ended {
                continue;
            }
            let hidden = g.hidden.contains(listing_id);
            let include = match show {
                "rejected" => ms.decision == Decision::Reject && !hidden,
                "hidden" => hidden,
                _ => ms.decision != Decision::Reject && !hidden,
            };
            if !include {
                continue;
            }
            items.push(FeedItem {
                listing_id: stored.id,
                source_item_id: stored.listing.source_item_id.clone(),
                title: stored.listing.title.clone(),
                url: stored.listing.url.clone(),
                delivered_price: stored.listing.delivered_price(),
                buying_options: stored.listing.buying_options.clone(),
                search_id: *search_id,
                search_name: search_names
                    .get(search_id)
                    .cloned()
                    .unwrap_or_else(|| format!("Search #{search_id}")),
                decision: ms.decision,
                tier: ms.tier.clone(),
                score: ms.score,
                reject_reason: ms.evaluation.reject_reason.clone(),
                headline: ms.evaluation.headline.clone(),
                expected_value: ms.evaluation.expected_value,
                max_offer: ms.evaluation.max_offer,
                hidden,
            });
        }
        items.sort_by(|a, b| {
            b.score
                .unwrap_or(-1)
                .cmp(&a.score.unwrap_or(-1))
                .then_with(|| a.listing_id.cmp(&b.listing_id))
        });
        Ok(items)
    }
}

pub use crate::postgres::{PostgresStore, PostgresStoreConfig};
