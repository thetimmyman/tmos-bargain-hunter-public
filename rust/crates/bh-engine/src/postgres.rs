//! Live PostgreSQL store backed by `sqlx` matching `src/bargain_hunter/migrations/001..004.sql`.

use std::time::Duration;

use async_trait::async_trait;
use bh_core::filter::SearchSpec;
use bh_core::models::{Decision, Evaluation, Listing};
use bh_core::notify::AlertMessage;
use bh_core::settings::AppSettings;
use chrono::{DateTime, Utc};
use indexmap::IndexMap;
use rust_decimal::Decimal;
use serde_json::{Map, Value};
use sqlx::postgres::PgPoolOptions;
use sqlx::types::Json;
use sqlx::{PgPool, Row};

use crate::store::{FeedItem, MatchState, NotificationRecord, Store, StoreError, Upserted};

const MIGRATION_LOCK_ID: i64 = 0x6268_6D69; // "bhmi" — matches db.py

const MIGRATIONS: &[(&str, &str)] = &[
    (
        "001",
        include_str!("../../../../src/bargain_hunter/migrations/001_init.sql"),
    ),
    (
        "002",
        include_str!("../../../../src/bargain_hunter/migrations/002_api_actions.sql"),
    ),
    (
        "003",
        include_str!("../../../../src/bargain_hunter/migrations/003_hidden_listings.sql"),
    ),
    (
        "004",
        include_str!(
            "../../../../src/bargain_hunter/migrations/004_notifications_latency_bigint.sql"
        ),
    ),
];

fn map_sqlx_err(e: sqlx::Error) -> StoreError {
    StoreError::Backend(e.to_string())
}

fn parse_decision(s: &str) -> Decision {
    match s {
        "match" => Decision::Match,
        "review" => Decision::Review,
        _ => Decision::Reject,
    }
}

/// Configuration for the live PostgreSQL store.
#[derive(Debug, Clone)]
pub struct PostgresStoreConfig {
    pub database_url: String,
    pub max_connections: u32,
}

impl PostgresStoreConfig {
    pub fn from_env() -> Result<Self, StoreError> {
        let database_url = std::env::var("BH_DATABASE_URL")
            .ok()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| StoreError::Backend("BH_DATABASE_URL is not set".to_string()))?;
        let max_connections = std::env::var("BH_DB_MAX_CONNECTIONS")
            .ok()
            .and_then(|s| s.parse::<u32>().ok())
            .unwrap_or(5);
        Ok(Self {
            database_url,
            max_connections,
        })
    }
}

/// Live PostgreSQL persistence adapter using runtime `sqlx::query`.
#[derive(Debug, Clone)]
pub struct PostgresStore {
    config: PostgresStoreConfig,
    pool: PgPool,
}

impl PostgresStore {
    /// Connect to PostgreSQL using the provided configuration.
    pub async fn connect(config: PostgresStoreConfig) -> Result<Self, StoreError> {
        let max_conns = config.max_connections.max(1);
        let pool = PgPoolOptions::new()
            .max_connections(max_conns)
            .acquire_timeout(Duration::from_secs(10))
            .connect(&config.database_url)
            .await
            .map_err(map_sqlx_err)?;
        Ok(Self { config, pool })
    }

    /// Construct a store from an already-connected `PgPool`.
    pub fn from_pool(config: PostgresStoreConfig, pool: PgPool) -> Self {
        Self { config, pool }
    }

    pub fn config(&self) -> &PostgresStoreConfig {
        &self.config
    }

    pub fn pool(&self) -> &PgPool {
        &self.pool
    }

    /// Apply embedded forward-only migrations (`001`..`004`) under the shared advisory lock.
    pub async fn migrate(&self) -> Result<Vec<String>, StoreError> {
        let mut conn = self.pool.acquire().await.map_err(map_sqlx_err)?;
        sqlx::query("SELECT pg_advisory_lock($1)")
            .bind(MIGRATION_LOCK_ID)
            .execute(&mut *conn)
            .await
            .map_err(map_sqlx_err)?;

        let result = async {
            sqlx::query(
                "CREATE TABLE IF NOT EXISTS schema_migrations (
                    version text PRIMARY KEY,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )",
            )
            .execute(&mut *conn)
            .await
            .map_err(map_sqlx_err)?;

            let done_rows = sqlx::query("SELECT version FROM schema_migrations")
                .fetch_all(&mut *conn)
                .await
                .map_err(map_sqlx_err)?;
            let done: std::collections::HashSet<String> = done_rows
                .into_iter()
                .filter_map(|r| r.try_get::<String, _>("version").ok())
                .collect();

            let mut applied = Vec::new();
            for &(version, sql) in MIGRATIONS {
                if done.contains(version) {
                    continue;
                }
                let mut tx = sqlx::Acquire::begin(&mut *conn)
                    .await
                    .map_err(map_sqlx_err)?;
                sqlx::raw_sql(sql)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_sqlx_err)?;
                sqlx::query("INSERT INTO schema_migrations (version) VALUES ($1)")
                    .bind(version)
                    .execute(&mut *tx)
                    .await
                    .map_err(map_sqlx_err)?;
                tx.commit().await.map_err(map_sqlx_err)?;
                tracing::info!(version, "applied migration");
                applied.push(version.to_string());
            }
            Ok(applied)
        }
        .await;

        let _ = sqlx::query("SELECT pg_advisory_unlock($1)")
            .bind(MIGRATION_LOCK_ID)
            .execute(&mut *conn)
            .await;

        result
    }

    /// Insert or update a saved search by name, returning its database ID.
    pub async fn upsert_search(&self, search: &SearchSpec) -> Result<i64, StoreError> {
        let notify_ids: Vec<i32> = search.notify_channel_ids.iter().map(|&id| id as i32).collect();
        let req_val = Value::Object(search.requirements.clone());
        let row = sqlx::query(
            "INSERT INTO saved_searches (
                name, source, enabled, keywords, exclude_keywords, category_ids,
                listing_types, condition_ids, max_delivered_price, item_location_country,
                seller_min_feedback_pct, seller_min_feedback_score, seller_exclude,
                poll_interval_s, priority, evaluator, requirements,
                notify_channel_ids, notify_min_tier, notify_min_score, price_drop_alert_pct
             ) VALUES (
                $1, $2, true, $3, $4, $5,
                $6, $7, $8, $9,
                $10, $11, $12,
                $13, $14, $15, $16,
                $17, $18, $19, $20
             )
             ON CONFLICT (name) DO UPDATE SET
                source = EXCLUDED.source,
                keywords = EXCLUDED.keywords,
                exclude_keywords = EXCLUDED.exclude_keywords,
                category_ids = EXCLUDED.category_ids,
                listing_types = EXCLUDED.listing_types,
                condition_ids = EXCLUDED.condition_ids,
                max_delivered_price = EXCLUDED.max_delivered_price,
                item_location_country = EXCLUDED.item_location_country,
                seller_min_feedback_pct = EXCLUDED.seller_min_feedback_pct,
                seller_min_feedback_score = EXCLUDED.seller_min_feedback_score,
                seller_exclude = EXCLUDED.seller_exclude,
                poll_interval_s = EXCLUDED.poll_interval_s,
                priority = EXCLUDED.priority,
                evaluator = EXCLUDED.evaluator,
                requirements = EXCLUDED.requirements,
                notify_channel_ids = EXCLUDED.notify_channel_ids,
                notify_min_tier = EXCLUDED.notify_min_tier,
                notify_min_score = EXCLUDED.notify_min_score,
                price_drop_alert_pct = EXCLUDED.price_drop_alert_pct,
                updated_at = now()
             RETURNING id",
        )
        .bind(&search.name)
        .bind(&search.source)
        .bind(&search.keywords)
        .bind(&search.exclude_keywords)
        .bind(&search.category_ids)
        .bind(&search.listing_types)
        .bind(&search.condition_ids)
        .bind(search.max_delivered_price)
        .bind(&search.item_location_country)
        .bind(search.seller_min_feedback_pct)
        .bind(search.seller_min_feedback_score.map(|v| v as i32))
        .bind(&search.seller_exclude)
        .bind(search.poll_interval_s.max(60) as i32)
        .bind(search.priority.clamp(1, 3) as i16)
        .bind(&search.evaluator)
        .bind(Json(&req_val))
        .bind(&notify_ids)
        .bind(&search.notify_min_tier)
        .bind(search.notify_min_score as i32)
        .bind(search.price_drop_alert_pct)
        .fetch_one(&self.pool)
        .await
        .map_err(map_sqlx_err)?;

        let id: i32 = row.try_get("id").map_err(map_sqlx_err)?;
        Ok(i64::from(id))
    }

    async fn upsert_listing_inner(
        &self,
        listing: &Listing,
        store_seller: bool,
        allow_retry: bool,
    ) -> Result<Upserted, StoreError> {
        let mut tx = self.pool.begin().await.map_err(map_sqlx_err)?;
        let seller = if store_seller {
            listing.seller_username.as_deref()
        } else {
            None
        };
        let raw_opt = if listing.raw.is_null()
            || listing.raw.as_object().is_some_and(|m| m.is_empty())
        {
            None
        } else {
            Some(Json(&listing.raw))
        };

        let existing = sqlx::query(
            "SELECT id, price, shipping_cost, current_bid, revision
             FROM listings
             WHERE source = $1 AND source_item_id = $2
             FOR UPDATE",
        )
        .bind(&listing.source)
        .bind(&listing.source_item_id)
        .fetch_optional(&mut *tx)
        .await
        .map_err(map_sqlx_err)?;

        let Some(row) = existing else {
            let inserted = sqlx::query(
                "INSERT INTO listings (
                    source, source_item_id, title, url, image_url, image_urls,
                    condition, condition_id, condition_description, description,
                    aspects, category_ids, buying_options, currency,
                    price, shipping_cost, shipping_known, current_bid, bid_count,
                    seller_username, seller_feedback_pct, seller_feedback_score,
                    location_country, location_postal, location_city,
                    item_created_at, item_end_at, details_fetched_at, raw
                 ) VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7, $8, $9, $10,
                    $11, $12, $13, $14,
                    $15, $16, $17, $18, $19,
                    $20, $21, $22,
                    $23, $24, $25,
                    $26, $27, CASE WHEN $28 THEN now() END, $29
                 )
                 ON CONFLICT (source, source_item_id) DO NOTHING
                 RETURNING id, revision",
            )
            .bind(&listing.source)
            .bind(&listing.source_item_id)
            .bind(&listing.title)
            .bind(&listing.url)
            .bind(&listing.image_url)
            .bind(&listing.image_urls)
            .bind(&listing.condition)
            .bind(&listing.condition_id)
            .bind(&listing.condition_description)
            .bind(&listing.description)
            .bind(Json(&listing.aspects))
            .bind(&listing.category_ids)
            .bind(&listing.buying_options)
            .bind(&listing.currency)
            .bind(listing.price)
            .bind(listing.shipping_cost)
            .bind(listing.shipping_known)
            .bind(listing.current_bid)
            .bind(listing.bid_count.map(|v| v as i32))
            .bind(seller)
            .bind(listing.seller_feedback_pct)
            .bind(listing.seller_feedback_score.map(|v| v as i32))
            .bind(&listing.location_country)
            .bind(&listing.location_postal)
            .bind(&listing.location_city)
            .bind(listing.item_created_at)
            .bind(listing.item_end_at)
            .bind(listing.details_fetched)
            .bind(raw_opt)
            .fetch_optional(&mut *tx)
            .await
            .map_err(map_sqlx_err)?;

            let Some(new_row) = inserted else {
                tx.rollback().await.map_err(map_sqlx_err)?;
                if allow_retry {
                    return Box::pin(self.upsert_listing_inner(listing, store_seller, false)).await;
                }
                return Err(StoreError::Backend(
                    "concurrent insert race on listings".to_string(),
                ));
            };

            let id: i64 = new_row.try_get("id").map_err(map_sqlx_err)?;
            let revision: i32 = new_row.try_get("revision").map_err(map_sqlx_err)?;

            sqlx::query(
                "INSERT INTO listing_price_history (listing_id, price, shipping_cost, current_bid)
                 VALUES ($1, $2, $3, $4)",
            )
            .bind(id)
            .bind(listing.price)
            .bind(listing.shipping_cost)
            .bind(listing.current_bid)
            .execute(&mut *tx)
            .await
            .map_err(map_sqlx_err)?;

            tx.commit().await.map_err(map_sqlx_err)?;
            return Ok(Upserted {
                id,
                revision: i64::from(revision),
                is_new: true,
                price_change: None,
            });
        };

        let id: i64 = row.try_get("id").map_err(map_sqlx_err)?;
        let old_price: Option<Decimal> = row.try_get("price").map_err(map_sqlx_err)?;
        let old_shipping: Option<Decimal> = row.try_get("shipping_cost").map_err(map_sqlx_err)?;
        let old_bid: Option<Decimal> = row.try_get("current_bid").map_err(map_sqlx_err)?;

        let old_ask = if listing.is_auction() && old_bid.is_some() {
            old_bid.unwrap_or(Decimal::ZERO)
        } else {
            old_price.unwrap_or(Decimal::ZERO)
        };
        let old_delivered = old_ask + old_shipping.unwrap_or(Decimal::ZERO);

        // Preserve shipping learned from details if a fresh summary omitted it.
        let (eff_shipping, eff_shipping_known, changed) =
            if !listing.shipping_known && old_shipping.is_some() {
                (
                    old_shipping,
                    true,
                    (old_price, old_bid) != (listing.price, listing.current_bid),
                )
            } else {
                (
                    listing.shipping_cost,
                    listing.shipping_known,
                    (old_price, old_shipping, old_bid)
                        != (listing.price, listing.shipping_cost, listing.current_bid),
                )
            };

        let details = listing.details_fetched;
        let bump_revision = changed || details;

        let updated = sqlx::query(
            "UPDATE listings SET
                title = $1,
                url = $2,
                image_url = COALESCE($3, image_url),
                image_urls = CASE WHEN $4 THEN $5 ELSE image_urls END,
                condition = $6,
                condition_id = $7,
                condition_description = COALESCE($8, condition_description),
                description = CASE WHEN $9 THEN $10 ELSE COALESCE(description, $11) END,
                aspects = CASE WHEN $12 THEN $13 ELSE aspects END,
                buying_options = $14,
                price = $15,
                shipping_cost = $16,
                shipping_known = $17,
                current_bid = $18,
                bid_count = $19,
                seller_username = COALESCE($20, seller_username),
                seller_feedback_pct = $21,
                seller_feedback_score = $22,
                item_end_at = COALESCE($23, item_end_at),
                status = 'active',
                last_seen_at = now(),
                details_fetched_at = CASE WHEN $24 THEN now() ELSE details_fetched_at END,
                raw = COALESCE($25, raw),
                revision = revision + CASE WHEN $26 THEN 1 ELSE 0 END,
                last_changed_at = CASE WHEN $27 THEN now() ELSE last_changed_at END
             WHERE id = $28
             RETURNING revision",
        )
        .bind(&listing.title)
        .bind(&listing.url)
        .bind(&listing.image_url)
        .bind(details)
        .bind(&listing.image_urls)
        .bind(&listing.condition)
        .bind(&listing.condition_id)
        .bind(&listing.condition_description)
        .bind(details)
        .bind(&listing.description)
        .bind(&listing.description)
        .bind(details)
        .bind(Json(&listing.aspects))
        .bind(&listing.buying_options)
        .bind(listing.price)
        .bind(eff_shipping)
        .bind(eff_shipping_known)
        .bind(listing.current_bid)
        .bind(listing.bid_count.map(|v| v as i32))
        .bind(seller)
        .bind(listing.seller_feedback_pct)
        .bind(listing.seller_feedback_score.map(|v| v as i32))
        .bind(listing.item_end_at)
        .bind(details)
        .bind(raw_opt)
        .bind(bump_revision)
        .bind(changed)
        .bind(id)
        .fetch_one(&mut *tx)
        .await
        .map_err(map_sqlx_err)?;

        let rev: i32 = updated.try_get("revision").map_err(map_sqlx_err)?;
        let mut delta = None;
        if changed {
            sqlx::query(
                "INSERT INTO listing_price_history (listing_id, price, shipping_cost, current_bid)
                 VALUES ($1, $2, $3, $4)
                 ON CONFLICT DO NOTHING",
            )
            .bind(id)
            .bind(listing.price)
            .bind(eff_shipping)
            .bind(listing.current_bid)
            .execute(&mut *tx)
            .await
            .map_err(map_sqlx_err)?;

            let new_ask = if listing.is_auction() && listing.current_bid.is_some() {
                listing.current_bid.unwrap_or(Decimal::ZERO)
            } else {
                listing.price.unwrap_or(Decimal::ZERO)
            };
            let new_delivered = new_ask + eff_shipping.unwrap_or(Decimal::ZERO);
            delta = Some(new_delivered - old_delivered);
        }

        tx.commit().await.map_err(map_sqlx_err)?;
        Ok(Upserted {
            id,
            revision: i64::from(rev),
            is_new: false,
            price_change: delta,
        })
    }
}

#[async_trait]
impl Store for PostgresStore {
    async fn load_settings(&self) -> Result<AppSettings, StoreError> {
        let rows = sqlx::query("SELECT key, value FROM settings")
            .fetch_all(&self.pool)
            .await
            .map_err(map_sqlx_err)?;
        let mut overrides = Map::new();
        for row in rows {
            let key: String = row.try_get("key").map_err(map_sqlx_err)?;
            let val: Json<Value> = row.try_get("value").map_err(map_sqlx_err)?;
            overrides.insert(key, val.0);
        }
        AppSettings::with_overrides(&Value::Object(overrides))
            .map_err(|e| StoreError::Backend(format!("invalid settings json: {e}")))
    }

    async fn list_searches(&self) -> Result<Vec<SearchSpec>, StoreError> {
        let rows = sqlx::query(
            "SELECT
                id, name, keywords, source, exclude_keywords, category_ids,
                listing_types, condition_ids, max_delivered_price, item_location_country,
                seller_min_feedback_pct, seller_min_feedback_score, seller_exclude,
                evaluator, requirements, notify_channel_ids, notify_min_tier,
                notify_min_score, price_drop_alert_pct, poll_interval_s, priority
             FROM saved_searches
             WHERE enabled = true
             ORDER BY priority, name",
        )
        .fetch_all(&self.pool)
        .await
        .map_err(map_sqlx_err)?;

        let mut out = Vec::with_capacity(rows.len());
        for row in rows {
            let id: i32 = row.try_get("id").map_err(map_sqlx_err)?;
            let req_val: Json<Value> = row.try_get("requirements").map_err(map_sqlx_err)?;
            let notify_ids: Vec<i32> = row.try_get("notify_channel_ids").map_err(map_sqlx_err)?;
            let seller_min_score: Option<i32> = row
                .try_get("seller_min_feedback_score")
                .map_err(map_sqlx_err)?;
            let notify_min_score: i32 = row.try_get("notify_min_score").map_err(map_sqlx_err)?;
            let poll_interval_s: i32 = row.try_get("poll_interval_s").map_err(map_sqlx_err)?;
            let priority: i16 = row.try_get("priority").map_err(map_sqlx_err)?;

            out.push(SearchSpec {
                id: i64::from(id),
                name: row.try_get("name").map_err(map_sqlx_err)?,
                keywords: row.try_get("keywords").map_err(map_sqlx_err)?,
                source: row.try_get("source").map_err(map_sqlx_err)?,
                exclude_keywords: row.try_get("exclude_keywords").map_err(map_sqlx_err)?,
                category_ids: row.try_get("category_ids").map_err(map_sqlx_err)?,
                listing_types: row.try_get("listing_types").map_err(map_sqlx_err)?,
                condition_ids: row.try_get("condition_ids").map_err(map_sqlx_err)?,
                max_delivered_price: row.try_get("max_delivered_price").map_err(map_sqlx_err)?,
                item_location_country: row
                    .try_get("item_location_country")
                    .map_err(map_sqlx_err)?,
                seller_min_feedback_pct: row
                    .try_get("seller_min_feedback_pct")
                    .map_err(map_sqlx_err)?,
                seller_min_feedback_score: seller_min_score.map(i64::from),
                seller_exclude: row.try_get("seller_exclude").map_err(map_sqlx_err)?,
                evaluator: row.try_get("evaluator").map_err(map_sqlx_err)?,
                requirements: req_val.0.as_object().cloned().unwrap_or_default(),
                notify_channel_ids: notify_ids.into_iter().map(i64::from).collect(),
                notify_min_tier: row.try_get("notify_min_tier").map_err(map_sqlx_err)?,
                notify_min_score: i64::from(notify_min_score),
                price_drop_alert_pct: row
                    .try_get("price_drop_alert_pct")
                    .map_err(map_sqlx_err)?,
                poll_interval_s: poll_interval_s.max(60) as u64,
                priority: priority.clamp(1, 3) as u8,
            });
        }
        Ok(out)
    }

    async fn add_api_calls(&self, source: &str, calls: u32) -> Result<(), StoreError> {
        if calls == 0 {
            return Ok(());
        }
        sqlx::query(
            "INSERT INTO api_usage (source, day, calls)
             VALUES ($1, (now() AT TIME ZONE 'America/Los_Angeles')::date, $2)
             ON CONFLICT (source, day)
             DO UPDATE SET calls = api_usage.calls + EXCLUDED.calls",
        )
        .bind(source)
        .bind(calls as i32)
        .execute(&self.pool)
        .await
        .map_err(map_sqlx_err)?;
        Ok(())
    }

    async fn calls_today(&self, source: &str) -> Result<u32, StoreError> {
        let row = sqlx::query(
            "SELECT calls FROM api_usage
             WHERE source = $1 AND day = (now() AT TIME ZONE 'America/Los_Angeles')::date",
        )
        .bind(source)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_sqlx_err)?;

        match row {
            Some(r) => {
                let calls: i32 = r.try_get("calls").map_err(map_sqlx_err)?;
                Ok(calls.max(0) as u32)
            }
            None => Ok(0),
        }
    }

    async fn upsert_listing(
        &self,
        listing: &Listing,
        store_seller: bool,
    ) -> Result<Upserted, StoreError> {
        self.upsert_listing_inner(listing, store_seller, true).await
    }

    async fn hydrate_details(
        &self,
        listing_id: i64,
        listing: &mut Listing,
    ) -> Result<(), StoreError> {
        let row = sqlx::query(
            "SELECT description, aspects, condition_description, image_urls, details_fetched_at
             FROM listings
             WHERE id = $1",
        )
        .bind(listing_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_sqlx_err)?;

        let Some(r) = row else {
            return Ok(());
        };
        let details_fetched_at: Option<DateTime<Utc>> =
            r.try_get("details_fetched_at").map_err(map_sqlx_err)?;
        if details_fetched_at.is_some() && !listing.details_fetched {
            let desc: Option<String> = r.try_get("description").map_err(map_sqlx_err)?;
            let cond_desc: Option<String> =
                r.try_get("condition_description").map_err(map_sqlx_err)?;
            let aspects: Json<IndexMap<String, Vec<String>>> =
                r.try_get("aspects").map_err(map_sqlx_err)?;
            let image_urls: Vec<String> = r.try_get("image_urls").map_err(map_sqlx_err)?;

            if let Some(d) = desc
                && !d.is_empty()
            {
                listing.description = Some(d);
            }
            if let Some(cd) = cond_desc
                && !cd.is_empty()
            {
                listing.condition_description = Some(cd);
            }
            if !aspects.0.is_empty() {
                listing.aspects = aspects.0;
            }
            if !image_urls.is_empty() {
                listing.image_urls = image_urls;
            }
            listing.details_fetched = true;
        }
        Ok(())
    }

    async fn mark_ended(&self, listing_id: i64) -> Result<(), StoreError> {
        sqlx::query("UPDATE listings SET status = 'ended' WHERE id = $1")
            .bind(listing_id)
            .execute(&self.pool)
            .await
            .map_err(map_sqlx_err)?;
        Ok(())
    }

    async fn match_state(
        &self,
        search_id: i64,
        listing_id: i64,
    ) -> Result<Option<MatchState>, StoreError> {
        let row = sqlx::query(
            "SELECT evaluated_revision, decision, tier, score, reject_reason, evaluation
             FROM search_matches
             WHERE search_id = $1 AND listing_id = $2",
        )
        .bind(search_id as i32)
        .bind(listing_id)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_sqlx_err)?;

        let Some(r) = row else {
            return Ok(None);
        };
        let evaluated_revision: i32 = r.try_get("evaluated_revision").map_err(map_sqlx_err)?;
        let decision_str: String = r.try_get("decision").map_err(map_sqlx_err)?;
        let decision = parse_decision(&decision_str);
        let tier: Option<String> = r.try_get("tier").map_err(map_sqlx_err)?;
        let score: Option<i32> = r.try_get("score").map_err(map_sqlx_err)?;
        let reject_reason: Option<String> = r.try_get("reject_reason").map_err(map_sqlx_err)?;
        let ev_val: Json<Value> = r.try_get("evaluation").map_err(map_sqlx_err)?;

        let evaluation = serde_json::from_value::<Evaluation>(ev_val.0).unwrap_or_else(|_| {
            let mut ev = Evaluation::new(decision);
            ev.tier = tier.clone();
            ev.score = score.map(i64::from);
            ev.reject_reason = reject_reason;
            ev
        });

        Ok(Some(MatchState {
            evaluated_revision: i64::from(evaluated_revision),
            decision,
            tier,
            score: score.map(i64::from),
            evaluation,
        }))
    }

    async fn record_evaluation(
        &self,
        search_id: i64,
        listing_id: i64,
        revision: i64,
        ev: &Evaluation,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO search_matches (
                search_id, listing_id, evaluated_revision, decision,
                tier, score, reject_reason, evaluation
             ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
             ON CONFLICT (search_id, listing_id) DO UPDATE SET
                evaluated_at = now(),
                evaluated_revision = EXCLUDED.evaluated_revision,
                decision = EXCLUDED.decision,
                tier = EXCLUDED.tier,
                score = EXCLUDED.score,
                reject_reason = EXCLUDED.reject_reason,
                evaluation = EXCLUDED.evaluation",
        )
        .bind(search_id as i32)
        .bind(listing_id)
        .bind(revision as i32)
        .bind(ev.decision.as_str())
        .bind(&ev.tier)
        .bind(ev.score.map(|s| s as i32))
        .bind(&ev.reject_reason)
        .bind(Json(ev))
        .execute(&self.pool)
        .await
        .map_err(map_sqlx_err)?;
        Ok(())
    }

    async fn is_hidden(&self, listing_id: i64) -> Result<bool, StoreError> {
        let row =
            sqlx::query("SELECT EXISTS (SELECT 1 FROM hidden_listings WHERE listing_id = $1) AS e")
                .bind(listing_id)
                .fetch_one(&self.pool)
                .await
                .map_err(map_sqlx_err)?;
        row.try_get("e").map_err(map_sqlx_err)
    }

    async fn set_hidden(&self, listing_id: i64, hidden: bool) -> Result<(), StoreError> {
        if hidden {
            sqlx::query(
                "INSERT INTO hidden_listings (listing_id) VALUES ($1)
                 ON CONFLICT (listing_id) DO NOTHING",
            )
            .bind(listing_id)
            .execute(&self.pool)
            .await
            .map_err(map_sqlx_err)?;
        } else {
            sqlx::query("DELETE FROM hidden_listings WHERE listing_id = $1")
                .bind(listing_id)
                .execute(&self.pool)
                .await
                .map_err(map_sqlx_err)?;
        }
        Ok(())
    }

    async fn has_initial_notification(&self, listing_id: i64) -> Result<bool, StoreError> {
        let row = sqlx::query(
            "SELECT EXISTS (
                SELECT 1 FROM notifications
                WHERE listing_id = $1 AND kind IN ('initial', 'price_drop')
             ) AS e",
        )
        .bind(listing_id)
        .fetch_one(&self.pool)
        .await
        .map_err(map_sqlx_err)?;
        row.try_get("e").map_err(map_sqlx_err)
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
        let status = if channel_ids.is_empty() {
            "dashboard_only"
        } else {
            "pending"
        };
        let ch_i32: Vec<i32> = channel_ids.iter().map(|&id| id as i32).collect();
        let row = sqlx::query(
            "INSERT INTO notifications (
                dedupe_key, search_id, listing_id, kind, tier, title, body, channel_ids, status
             ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
             ON CONFLICT (dedupe_key) DO NOTHING
             RETURNING id, created_at",
        )
        .bind(dedupe_key)
        .bind(search_id.map(|v| v as i32))
        .bind(listing_id)
        .bind(kind)
        .bind(&msg.tier)
        .bind(&msg.title)
        .bind(&msg.body)
        .bind(&ch_i32)
        .bind(status)
        .fetch_optional(&self.pool)
        .await
        .map_err(map_sqlx_err)?;

        let Some(r) = row else {
            return Ok(None);
        };
        let id: i64 = r.try_get("id").map_err(map_sqlx_err)?;
        let created_at: DateTime<Utc> = r.try_get("created_at").map_err(map_sqlx_err)?;
        Ok(Some(NotificationRecord {
            id,
            dedupe_key: dedupe_key.to_string(),
            search_id,
            listing_id,
            kind: kind.to_string(),
            message: msg.clone(),
            channel_ids: channel_ids.to_vec(),
            status: status.to_string(),
            created_at,
        }))
    }

    async fn mark_notification_sent(&self, notification_id: i64) -> Result<(), StoreError> {
        sqlx::query(
            "UPDATE notifications
             SET status = 'sent',
                 attempts = attempts + 1,
                 sent_at = now(),
                 error = NULL,
                 latency_ms = (
                     SELECT (extract(epoch FROM now() - l.first_seen_at) * 1000)::bigint
                     FROM listings l
                     WHERE l.id = notifications.listing_id
                 )
             WHERE id = $1",
        )
        .bind(notification_id)
        .execute(&self.pool)
        .await
        .map_err(map_sqlx_err)?;
        Ok(())
    }

    async fn heartbeat(&self, worker_name: &str) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO heartbeats (name, at, info)
             VALUES ($1, now(), '{}'::jsonb)
             ON CONFLICT (name) DO UPDATE SET at = now()",
        )
        .bind(worker_name)
        .execute(&self.pool)
        .await
        .map_err(map_sqlx_err)?;
        Ok(())
    }

    async fn last_heartbeat(&self, worker_name: &str) -> Result<Option<DateTime<Utc>>, StoreError> {
        let row = sqlx::query("SELECT at FROM heartbeats WHERE name = $1")
            .bind(worker_name)
            .fetch_optional(&self.pool)
            .await
            .map_err(map_sqlx_err)?;
        match row {
            Some(r) => Ok(Some(r.try_get("at").map_err(map_sqlx_err)?)),
            None => Ok(None),
        }
    }

    async fn feed(&self, show: &str) -> Result<Vec<FeedItem>, StoreError> {
        let where_clause = match show {
            "hidden" => "l.status = 'active' AND h.listing_id IS NOT NULL",
            "rejected" => "l.status = 'active' AND m.decision = 'reject' AND h.listing_id IS NULL",
            _ => "l.status = 'active' AND m.decision <> 'reject' AND h.listing_id IS NULL",
        };
        let sql = format!(
            "SELECT
                l.id AS listing_id,
                l.source_item_id,
                l.title,
                l.url,
                l.price,
                l.shipping_cost,
                l.current_bid,
                l.buying_options,
                m.search_id,
                s.name AS search_name,
                m.decision,
                m.tier,
                m.score,
                m.reject_reason,
                m.evaluation,
                (h.listing_id IS NOT NULL) AS hidden
             FROM search_matches m
             JOIN listings l ON l.id = m.listing_id
             JOIN saved_searches s ON s.id = m.search_id
             LEFT JOIN hidden_listings h ON h.listing_id = l.id
             WHERE {where_clause}
             ORDER BY m.score DESC NULLS LAST, l.id ASC"
        );

        let rows = sqlx::query(&sql)
            .fetch_all(&self.pool)
            .await
            .map_err(map_sqlx_err)?;

        let mut items = Vec::with_capacity(rows.len());
        for row in rows {
            let listing_id: i64 = row.try_get("listing_id").map_err(map_sqlx_err)?;
            let buying_options: Vec<String> = row.try_get("buying_options").map_err(map_sqlx_err)?;
            let price: Option<Decimal> = row.try_get("price").map_err(map_sqlx_err)?;
            let shipping_cost: Option<Decimal> =
                row.try_get("shipping_cost").map_err(map_sqlx_err)?;
            let current_bid: Option<Decimal> = row.try_get("current_bid").map_err(map_sqlx_err)?;
            let is_auction = buying_options.iter().any(|o| o == "AUCTION")
                && !buying_options.iter().any(|o| o == "FIXED_PRICE");
            let ask = if is_auction && current_bid.is_some() {
                current_bid
            } else {
                price
            };
            let delivered_price = ask.map(|a| a + shipping_cost.unwrap_or(Decimal::ZERO));

            let search_id: i32 = row.try_get("search_id").map_err(map_sqlx_err)?;
            let decision_str: String = row.try_get("decision").map_err(map_sqlx_err)?;
            let score: Option<i32> = row.try_get("score").map_err(map_sqlx_err)?;
            let ev_val: Json<Value> = row.try_get("evaluation").map_err(map_sqlx_err)?;

            let headline = ev_val
                .0
                .get("headline")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let expected_value = ev_val.0.get("expected_value").and_then(Value::as_f64);
            let max_offer = ev_val.0.get("max_offer").and_then(Value::as_f64);

            items.push(FeedItem {
                listing_id,
                source_item_id: row.try_get("source_item_id").map_err(map_sqlx_err)?,
                title: row.try_get("title").map_err(map_sqlx_err)?,
                url: row.try_get("url").map_err(map_sqlx_err)?,
                delivered_price,
                buying_options,
                search_id: i64::from(search_id),
                search_name: row.try_get("search_name").map_err(map_sqlx_err)?,
                decision: parse_decision(&decision_str),
                tier: row.try_get("tier").map_err(map_sqlx_err)?,
                score: score.map(i64::from),
                reject_reason: row.try_get("reject_reason").map_err(map_sqlx_err)?,
                headline,
                expected_value,
                max_offer,
                hidden: row.try_get("hidden").map_err(map_sqlx_err)?,
            });
        }
        Ok(items)
    }
}
