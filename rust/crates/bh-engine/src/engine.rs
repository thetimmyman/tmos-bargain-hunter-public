//! The 3-stage discovery pipeline for one saved search.

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use bh_core::filter::{SearchSpec, build_query, generic_filter};
use bh_core::get_evaluator;
use bh_core::models::{Decision, Evaluation, Listing, tier_rank};
use bh_core::notify::{compose, passes_threshold};
use bh_core::scoring::combine;
use bh_core::settings::AppSettings;
use rust_decimal::Decimal;
use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::notifier::{Notifier, NotifyError};
use crate::source::{Source, SourceError};
use crate::store::{MatchState, Store, StoreError, Upserted};

#[derive(Debug, Error)]
pub enum EngineError {
    #[error("unknown source: {0}")]
    UnknownSource(String),
    #[error(transparent)]
    Source(#[from] SourceError),
    #[error(transparent)]
    Store(#[from] StoreError),
    #[error(transparent)]
    Notify(#[from] NotifyError),
}

#[derive(Debug, Default, Clone, Serialize, Deserialize)]
pub struct PollResult {
    pub api_calls: u32,
    pub items_seen: usize,
    pub new_items: usize,
    pub changed_items: usize,
    pub matches: usize,
    pub reviews: usize,
    pub rejects: usize,
    pub notified: Vec<i64>,
}

struct Candidate {
    listing: Listing,
    up: Upserted,
}

pub struct Engine {
    store: Arc<dyn Store>,
    sources: HashMap<String, Arc<dyn Source>>,
    notifier: Arc<dyn Notifier>,
}

impl Engine {
    pub fn new(
        store: Arc<dyn Store>,
        sources: HashMap<String, Arc<dyn Source>>,
        notifier: Arc<dyn Notifier>,
    ) -> Self {
        Self {
            store,
            sources,
            notifier,
        }
    }

    pub async fn poll(
        &self,
        search: &SearchSpec,
        settings: &AppSettings,
        detail_budget: usize,
    ) -> Result<PollResult, EngineError> {
        let source = self
            .sources
            .get(&search.source)
            .ok_or_else(|| EngineError::UnknownSource(search.source.clone()))?;
        let evaluator = get_evaluator(&search.evaluator);
        let mut res = PollResult::default();

        let page = source.search(&build_query(search)).await?;
        res.api_calls += page.calls;
        res.items_seen = page.listings.len();
        self.store.add_api_calls(source.name(), page.calls).await?;

        let store_seller = settings.privacy.store_seller_ids;
        let mut todo: Vec<Candidate> = Vec::new();

        for mut listing in page.listings {
            let up = self.store.upsert_listing(&listing, store_seller).await?;
            if up.is_new {
                res.new_items += 1;
            }
            if up.price_change.is_some() {
                res.changed_items += 1;
            }
            if let Some(state) = self.store.match_state(search.id, up.id).await?
                && state.evaluated_revision >= up.revision {
                    continue;
                }
            if !up.is_new {
                self.store.hydrate_details(up.id, &mut listing).await?;
            }
            todo.push(Candidate { listing, up });
        }

        // Stage 1: deterministic, summary-only filters.
        let mut survivors: Vec<Candidate> = Vec::new();
        for c in todo {
            let quick_ev = if let Some(reason) = generic_filter(&c.listing, search) {
                Some(Evaluation::reject(reason))
            } else {
                evaluator.quick(&c.listing, search, settings)
            };
            if let Some(ev) = quick_ev {
                let scored = combine(ev, settings, None, false);
                self.store
                    .record_evaluation(search.id, c.up.id, c.up.revision, &scored)
                    .await?;
                res.rejects += 1;
            } else {
                survivors.push(c);
            }
        }

        // Stage 2: detail fetch, cheapest first, within this poll's allowance.
        let mut need_indices: Vec<usize> = survivors
            .iter()
            .enumerate()
            .filter(|(_, c)| evaluator.wants_details(&c.listing, search))
            .map(|(i, _)| i)
            .collect();
        need_indices.sort_by(|&a, &b| {
            let pa = survivors[a]
                .listing
                .delivered_price()
                .unwrap_or(Decimal::MAX);
            let pb = survivors[b]
                .listing
                .delivered_price()
                .unwrap_or(Decimal::MAX);
            pa.cmp(&pb)
        });
        need_indices.truncate(detail_budget);

        let mut gone_ids: HashSet<String> = HashSet::new();
        if !need_indices.is_empty() {
            let to_fetch: Vec<Listing> = need_indices
                .iter()
                .map(|&i| survivors[i].listing.clone())
                .collect();
            let (enriched, calls) = source.get_details(&to_fetch).await?;
            res.api_calls += calls;
            self.store.add_api_calls(source.name(), calls).await?;
            let by_id: HashMap<String, Listing> = enriched
                .into_iter()
                .map(|l| (l.source_item_id.clone(), l))
                .collect();
            for &idx in &need_indices {
                let item_id = survivors[idx].listing.source_item_id.clone();
                if let Some(enriched_l) = by_id.get(&item_id) {
                    survivors[idx].listing = enriched_l.clone();
                    survivors[idx].up = self
                        .store
                        .upsert_listing(&survivors[idx].listing, store_seller)
                        .await?;
                } else {
                    self.store.mark_ended(survivors[idx].up.id).await?;
                    gone_ids.insert(item_id);
                }
            }
        }
        survivors.retain(|c| !gone_ids.contains(&c.listing.source_item_id));

        // Stage 3: full evaluation, record, alert.
        for c in survivors {
            let previous = self.store.match_state(search.id, c.up.id).await?;
            let mut ev = evaluator.evaluate(&c.listing, search, settings);
            if !c.listing.details_fetched && evaluator.wants_details(&c.listing, search) {
                ev.flags
                    .push("details not fetched yet (API budget)".to_string());
            }
            self.store
                .record_evaluation(search.id, c.up.id, c.up.revision, &ev)
                .await?;
            match ev.decision {
                Decision::Match => res.matches += 1,
                Decision::Review => res.reviews += 1,
                Decision::Reject => res.rejects += 1,
            }
            if let Some(nid) = self
                .maybe_notify(search, &c, &ev, previous.as_ref())
                .await?
            {
                res.notified.push(nid);
            }
        }

        Ok(res)
    }

    async fn maybe_notify(
        &self,
        search: &SearchSpec,
        c: &Candidate,
        ev: &Evaluation,
        previous: Option<&MatchState>,
    ) -> Result<Option<i64>, EngineError> {
        if !passes_threshold(ev, &search.notify_min_tier, search.notify_min_score) {
            return Ok(None);
        }
        if self.store.is_hidden(c.up.id).await? {
            return Ok(None);
        }
        let already = self.store.has_initial_notification(c.up.id).await?;
        let (key, kind) = if !already {
            (format!("l{}:initial", c.up.id), "initial")
        } else {
            let drop = c.up.price_change;
            let deliv = c.listing.delivered_price().unwrap_or(Decimal::ZERO);
            let old = deliv - drop.unwrap_or(Decimal::ZERO);
            let qualifies_drop = match drop {
                Some(d) if d < Decimal::ZERO && old > Decimal::ZERO => {
                    (-d / old * Decimal::from(100)) >= search.price_drop_alert_pct
                }
                _ => false,
            };
            if qualifies_drop {
                (format!("l{}:drop:{deliv}", c.up.id), "price_drop")
            } else {
                let upgraded = previous
                    .and_then(|p| p.tier.as_deref())
                    .is_some_and(|prev_t| {
                        tier_rank(ev.tier.as_deref()) > tier_rank(Some(prev_t))
                    });
                if !upgraded {
                    return Ok(None);
                }
                (
                    format!(
                        "l{}:tier:{}",
                        c.up.id,
                        ev.tier.as_deref().unwrap_or("none")
                    ),
                    "update",
                )
            }
        };

        let msg = compose(
            &c.listing,
            ev,
            kind,
            std::slice::from_ref(&search.name),
            "",
        );
        let claimed = self
            .store
            .claim_notification(
                &key,
                Some(search.id),
                Some(c.up.id),
                kind,
                &msg,
                &search.notify_channel_ids,
            )
            .await?;
        if let Some(rec) = claimed {
            if !search.notify_channel_ids.is_empty() {
                self.notifier.deliver(rec.id, &msg).await?;
                self.store.mark_notification_sent(rec.id).await?;
            }
            return Ok(Some(rec.id));
        }
        Ok(None)
    }
}
