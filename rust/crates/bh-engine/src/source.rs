//! Async marketplace source trait, FixtureSource, and live eBay Browse API client.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use base64::Engine as _;
use base64::engine::general_purpose::STANDARD as BASE64;
use bh_core::ebay::{apply_item_detail, build_filter, parse_summary};
use bh_core::filter::{SearchPage, SearchQuery};
use bh_core::fixture::FixtureReader;
use bh_core::models::Listing;
use percent_encoding::{NON_ALPHANUMERIC, utf8_percent_encode};
use reqwest::header::{AUTHORIZATION, HeaderMap, HeaderName, HeaderValue};
use serde_json::Value;
use thiserror::Error;
use tokio::sync::Mutex;

const EBAY_OAUTH_SCOPE: &str = "https://api.ebay.com/oauth/api_scope";
const DEFAULT_RATE_LIMIT_RETRY_AFTER_S: f64 = 900.0;

#[derive(Debug, Error)]
pub enum SourceError {
    #[error("{message}")]
    Request {
        message: String,
        retry_after_s: Option<f64>,
        fatal: bool,
    },
    #[error("source unavailable: {0}")]
    Unavailable(String),
}

impl SourceError {
    pub fn retryable(message: impl Into<String>, retry_after_s: Option<f64>) -> Self {
        Self::Request {
            message: message.into(),
            retry_after_s,
            fatal: false,
        }
    }

    pub fn fatal(message: impl Into<String>) -> Self {
        Self::Request {
            message: message.into(),
            retry_after_s: None,
            fatal: true,
        }
    }

    pub fn is_fatal(&self) -> bool {
        match self {
            Self::Request { fatal, .. } => *fatal,
            Self::Unavailable(_) => true,
        }
    }

    pub fn retry_after(&self) -> Option<f64> {
        match self {
            Self::Request { retry_after_s, .. } => *retry_after_s,
            Self::Unavailable(_) => None,
        }
    }
}

#[async_trait]
pub trait Source: Send + Sync {
    fn name(&self) -> &str;
    fn configured(&self) -> bool;
    async fn search(&self, query: &SearchQuery) -> Result<SearchPage, SourceError>;
    async fn get_details(&self, items: &[Listing]) -> Result<(Vec<Listing>, u32), SourceError>;
    async fn refresh(&self, source_item_id: &str) -> Result<(Option<Listing>, u32), SourceError>;
}

/// Offline fixture-backed source wrapping `bh_core::fixture::FixtureReader`.
#[derive(Debug, Clone)]
pub struct FixtureSource {
    reader: FixtureReader,
}

impl FixtureSource {
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self {
            reader: FixtureReader::new(path),
        }
    }
}

#[async_trait]
impl Source for FixtureSource {
    fn name(&self) -> &str {
        &self.reader.name
    }

    fn configured(&self) -> bool {
        self.reader.configured()
    }

    async fn search(&self, query: &SearchQuery) -> Result<SearchPage, SourceError> {
        self.reader
            .search_sync(query)
            .map_err(|e| SourceError::fatal(format!("fixture read error: {e}")))
    }

    async fn get_details(&self, items: &[Listing]) -> Result<(Vec<Listing>, u32), SourceError> {
        self.reader
            .get_details_sync(items)
            .map_err(|e| SourceError::fatal(format!("fixture detail error: {e}")))
    }

    async fn refresh(&self, source_item_id: &str) -> Result<(Option<Listing>, u32), SourceError> {
        self.reader
            .refresh_sync(source_item_id)
            .map_err(|e| SourceError::fatal(format!("fixture refresh error: {e}")))
    }
}

/// Configuration for the official eBay Browse REST API adapter.
#[derive(Debug, Clone)]
pub struct EbayBrowseConfig {
    pub client_id: String,
    pub client_secret: String,
    pub environment: String, // "production" | "sandbox"
    pub marketplace: String, // "EBAY_US"
    pub buyer_postal: String,
}

impl EbayBrowseConfig {
    pub fn from_env() -> Self {
        Self {
            client_id: std::env::var("EBAY_CLIENT_ID").unwrap_or_default(),
            client_secret: std::env::var("EBAY_CLIENT_SECRET").unwrap_or_default(),
            environment: std::env::var("EBAY_ENVIRONMENT")
                .ok()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "production".to_string()),
            marketplace: std::env::var("EBAY_MARKETPLACE")
                .ok()
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "EBAY_US".to_string()),
            buyer_postal: std::env::var("EBAY_BUYER_POSTAL").unwrap_or_default(),
        }
    }

    pub fn api_root(&self) -> &'static str {
        match self.environment.as_str() {
            "sandbox" => "https://api.sandbox.ebay.com",
            _ => "https://api.ebay.com",
        }
    }

    pub fn configured(&self) -> bool {
        !self.client_id.is_empty() && !self.client_secret.is_empty()
    }
}

#[derive(Debug, Clone)]
struct CachedToken {
    access_token: String,
    expires_at: Instant,
}

/// Live eBay Browse REST API client using `reqwest` (rustls) and OAuth2 client credentials.
#[derive(Debug, Clone)]
pub struct EbayBrowseClient {
    config: EbayBrowseConfig,
    base_url: String,
    http: reqwest::Client,
    token: Arc<Mutex<Option<CachedToken>>>,
}

impl EbayBrowseClient {
    pub fn new(config: EbayBrowseConfig) -> Self {
        let base_url = config.api_root().to_string();
        Self::with_base_url(config, base_url)
    }

    /// Construct a client pointed at a custom base URL (e.g. a local mock server for tests).
    pub fn with_base_url(config: EbayBrowseConfig, base_url: impl Into<String>) -> Self {
        let http = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(15))
            .build()
            .expect("reqwest client builder should succeed");
        Self {
            config,
            base_url: base_url.into().trim_end_matches('/').to_string(),
            http,
            token: Arc::new(Mutex::new(None)),
        }
    }

    pub fn config(&self) -> &EbayBrowseConfig {
        &self.config
    }

    pub fn base_url(&self) -> &str {
        &self.base_url
    }

    async fn app_token(&self) -> Result<String, SourceError> {
        if !self.configured() {
            return Err(SourceError::Unavailable(
                "eBay credentials are not configured (EBAY_CLIENT_ID / EBAY_CLIENT_SECRET)"
                    .to_string(),
            ));
        }

        let mut guard = self.token.lock().await;
        if let Some(ref cached) = *guard
            && Instant::now() < cached.expires_at
        {
            return Ok(cached.access_token.clone());
        }

        let basic = BASE64.encode(format!(
            "{}:{}",
            self.config.client_id, self.config.client_secret
        ));
        let url = format!("{}/identity/v1/oauth2/token", self.base_url);
        let resp = self
            .http
            .post(&url)
            .header(AUTHORIZATION, format!("Basic {basic}"))
            .form(&[
                ("grant_type", "client_credentials"),
                ("scope", EBAY_OAUTH_SCOPE),
            ])
            .send()
            .await
            .map_err(|e| SourceError::retryable(format!("eBay token request failed: {e}"), None))?;

        let status = resp.status();
        let retry_after = parse_retry_after(&resp);
        if status.as_u16() == 400 || status.as_u16() == 401 {
            return Err(SourceError::fatal(
                "eBay rejected the application credentials",
            ));
        }
        if status.as_u16() == 429 {
            return Err(SourceError::retryable(
                "eBay token endpoint rate limited",
                retry_after.or(Some(DEFAULT_RATE_LIMIT_RETRY_AFTER_S)),
            ));
        }
        if !status.is_success() {
            return Err(SourceError::retryable(
                format!("eBay token endpoint returned {}", status.as_u16()),
                retry_after,
            ));
        }

        let body: Value = resp.json().await.map_err(|e| {
            SourceError::retryable(format!("invalid eBay token JSON: {e}"), None)
        })?;
        let access_token = body
            .get("access_token")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .ok_or_else(|| SourceError::fatal("eBay token response missing access_token"))?
            .to_string();
        let expires_in = body
            .get("expires_in")
            .and_then(Value::as_u64)
            .unwrap_or(7200);
        let safety_margin = if expires_in > 120 {
            120
        } else {
            expires_in / 2
        };
        let expires_at = Instant::now() + Duration::from_secs(expires_in.saturating_sub(safety_margin));
        *guard = Some(CachedToken {
            access_token: access_token.clone(),
            expires_at,
        });
        Ok(access_token)
    }

    fn build_headers(&self, token: &str) -> Result<HeaderMap, SourceError> {
        let mut headers = HeaderMap::new();
        headers.insert(
            AUTHORIZATION,
            HeaderValue::from_str(&format!("Bearer {token}"))
                .map_err(|e| SourceError::fatal(format!("invalid bearer token header: {e}")))?,
        );
        headers.insert(
            HeaderName::from_static("x-ebay-c-marketplace-id"),
            HeaderValue::from_str(&self.config.marketplace)
                .map_err(|e| SourceError::fatal(format!("invalid marketplace header: {e}")))?,
        );
        if !self.config.buyer_postal.is_empty() {
            let country = self
                .config
                .marketplace
                .strip_prefix("EBAY_")
                .unwrap_or(&self.config.marketplace);
            let ctx_raw = format!("country={country},zip={}", self.config.buyer_postal);
            let encoded = utf8_percent_encode(&ctx_raw, NON_ALPHANUMERIC).to_string();
            headers.insert(
                HeaderName::from_static("x-ebay-c-enduserctx"),
                HeaderValue::from_str(&format!("contextualLocation={encoded}"))
                    .map_err(|e| SourceError::fatal(format!("invalid enduserctx header: {e}")))?,
            );
        }
        Ok(headers)
    }

    async fn get_with_auth(
        &self,
        path: &str,
        params: &[(&str, String)],
    ) -> Result<reqwest::Response, SourceError> {
        let url = format!("{}{path}", self.base_url);
        for attempt in 1..=2 {
            let token = self.app_token().await?;
            let headers = self.build_headers(&token)?;
            let mut req = self.http.get(&url).headers(headers);
            if !params.is_empty() {
                req = req.query(params);
            }
            let resp = req.send().await.map_err(|e| {
                SourceError::retryable(format!("eBay request failed: {e}"), None)
            })?;
            if resp.status().as_u16() == 401 && attempt == 1 {
                // Token expired early or revoked; clear cache and refresh once.
                *self.token.lock().await = None;
                continue;
            }
            return Ok(resp);
        }
        unreachable!("loop always returns on attempt 2")
    }
}

fn parse_retry_after(resp: &reqwest::Response) -> Option<f64> {
    resp.headers()
        .get(reqwest::header::RETRY_AFTER)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<f64>().ok())
}

fn extract_error_text(body: &str) -> String {
    if let Ok(val) = serde_json::from_str::<Value>(body)
        && let Some(errs) = val.get("errors").and_then(Value::as_array)
    {
        let joined = errs
            .iter()
            .map(|e| {
                let id = e
                    .get("errorId")
                    .map(|v| v.to_string())
                    .unwrap_or_else(|| "?".to_string());
                let msg = e
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("unknown");
                format!("{id}: {msg}")
            })
            .collect::<Vec<_>>()
            .join("; ");
        if !joined.is_empty() {
            return joined.chars().take(300).collect();
        }
    }
    body.chars().take(200).collect()
}

#[async_trait]
impl Source for EbayBrowseClient {
    fn name(&self) -> &str {
        "ebay"
    }

    fn configured(&self) -> bool {
        self.config.configured()
    }

    async fn search(&self, query: &SearchQuery) -> Result<SearchPage, SourceError> {
        let limit = query.limit.clamp(1, 200);
        let mut params = vec![
            ("q", query.keywords.clone()),
            ("sort", "newlyListed".to_string()),
            ("limit", limit.to_string()),
        ];
        if !query.category_ids.is_empty() {
            params.push(("category_ids", query.category_ids.join(",")));
        }
        let filter = build_filter(query);
        if !filter.is_empty() {
            params.push(("filter", filter));
        }

        let resp = self
            .get_with_auth("/buy/browse/v1/item_summary/search", &params)
            .await?;
        let status = resp.status();
        let retry_after = parse_retry_after(&resp);

        if status.as_u16() == 429 {
            return Err(SourceError::retryable(
                "eBay rate limit reached",
                retry_after.or(Some(DEFAULT_RATE_LIMIT_RETRY_AFTER_S)),
            ));
        }
        if status.as_u16() == 403 {
            let text = resp.text().await.unwrap_or_default();
            return Err(SourceError::fatal(format!(
                "eBay denied Browse API access (403: {}); the keyset may need Buy API production approval",
                extract_error_text(&text)
            )));
        }
        if status.as_u16() == 401 {
            let text = resp.text().await.unwrap_or_default();
            return Err(SourceError::fatal(format!(
                "eBay rejected OAuth token after refresh (401: {})",
                extract_error_text(&text)
            )));
        }
        if !status.is_success() {
            let text = resp.text().await.unwrap_or_default();
            return Err(SourceError::retryable(
                format!(
                    "eBay search returned {}: {}",
                    status.as_u16(),
                    extract_error_text(&text)
                ),
                retry_after,
            ));
        }

        let body: Value = resp.json().await.map_err(|e| {
            SourceError::retryable(format!("invalid eBay search JSON: {e}"), None)
        })?;
        let listings = body
            .get("itemSummaries")
            .and_then(Value::as_array)
            .map(|arr| arr.iter().map(parse_summary).collect())
            .unwrap_or_default();
        let total = body.get("total").and_then(Value::as_u64);
        Ok(SearchPage {
            listings,
            total,
            calls: 1,
        })
    }

    async fn get_details(&self, items: &[Listing]) -> Result<(Vec<Listing>, u32), SourceError> {
        let mut calls = 0u32;
        let mut out = Vec::with_capacity(items.len());
        for item in items {
            let encoded_id = utf8_percent_encode(&item.source_item_id, NON_ALPHANUMERIC).to_string();
            let path = format!("/buy/browse/v1/item/{encoded_id}");
            let resp = self.get_with_auth(&path, &[]).await?;
            calls += 1;

            let status = resp.status();
            let retry_after = parse_retry_after(&resp);
            if status.as_u16() == 429 {
                return Err(SourceError::retryable(
                    "eBay rate limit reached",
                    retry_after.or(Some(DEFAULT_RATE_LIMIT_RETRY_AFTER_S)),
                ));
            }
            if status.as_u16() == 403 {
                let text = resp.text().await.unwrap_or_default();
                return Err(SourceError::fatal(format!(
                    "eBay denied Browse API access (403: {})",
                    extract_error_text(&text)
                )));
            }
            if status.as_u16() == 401 {
                let text = resp.text().await.unwrap_or_default();
                return Err(SourceError::fatal(format!(
                    "eBay rejected OAuth token after refresh (401: {})",
                    extract_error_text(&text)
                )));
            }
            if status.as_u16() == 404 {
                // Ended between search and detail fetch.
                continue;
            }
            if !status.is_success() {
                tracing::warn!(
                    item_id = %item.source_item_id,
                    status = status.as_u16(),
                    "eBay getItem returned non-success status"
                );
                out.push(item.clone());
                continue;
            }
            match resp.json::<Value>().await {
                Ok(body) => out.push(apply_item_detail(item.clone(), &body)),
                Err(e) => {
                    tracing::warn!(
                        item_id = %item.source_item_id,
                        error = %e,
                        "failed to parse eBay getItem JSON"
                    );
                    out.push(item.clone());
                }
            }
        }
        Ok((out, calls))
    }

    async fn refresh(&self, source_item_id: &str) -> Result<(Option<Listing>, u32), SourceError> {
        let encoded_id = utf8_percent_encode(source_item_id, NON_ALPHANUMERIC).to_string();
        let path = format!("/buy/browse/v1/item/{encoded_id}");
        let resp = self.get_with_auth(&path, &[]).await?;
        let status = resp.status();
        let retry_after = parse_retry_after(&resp);

        if status.as_u16() == 404 {
            return Ok((None, 1));
        }
        if status.as_u16() == 429 {
            return Err(SourceError::retryable(
                "eBay rate limit reached",
                retry_after.or(Some(DEFAULT_RATE_LIMIT_RETRY_AFTER_S)),
            ));
        }
        if status.as_u16() == 403 {
            let text = resp.text().await.unwrap_or_default();
            return Err(SourceError::fatal(format!(
                "eBay denied Browse API access (403: {})",
                extract_error_text(&text)
            )));
        }
        if status.as_u16() == 401 {
            let text = resp.text().await.unwrap_or_default();
            return Err(SourceError::fatal(format!(
                "eBay rejected OAuth token after refresh (401: {})",
                extract_error_text(&text)
            )));
        }
        if !status.is_success() {
            let text = resp.text().await.unwrap_or_default();
            return Err(SourceError::retryable(
                format!(
                    "eBay getItem returned {}: {}",
                    status.as_u16(),
                    extract_error_text(&text)
                ),
                retry_after,
            ));
        }

        let item: Value = resp.json().await.map_err(|e| {
            SourceError::retryable(format!("invalid eBay getItem JSON: {e}"), None)
        })?;
        let out_of_stock = item
            .get("estimatedAvailabilities")
            .and_then(Value::as_array)
            .and_then(|arr| arr.first())
            .and_then(|a| a.get("estimatedAvailabilityStatus"))
            .and_then(Value::as_str)
            == Some("OUT_OF_STOCK");
        if out_of_stock {
            return Ok((None, 1));
        }
        let listing = apply_item_detail(parse_summary(&item), &item);
        Ok((Some(listing), 1))
    }
}
