//! Offline-testable Axum web dashboard & JSON API skeleton for tmos-bargain-hunter.

use std::sync::Arc;

use axum::extract::{Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{Html, IntoResponse};
use axum::routing::get;
use axum::{Json, Router};
use bh_core::catalog::Catalog;
use bh_engine::Store;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Clone)]
pub struct AppState {
    pub store: Arc<dyn Store>,
    pub api_token: Option<String>,
}

impl AppState {
    pub fn new(store: Arc<dyn Store>, api_token: Option<String>) -> Self {
        Self { store, api_token }
    }
}

#[derive(Debug, Deserialize)]
pub struct FeedQuery {
    #[serde(default = "default_show")]
    pub show: String,
}

fn default_show() -> String {
    "deals".to_string()
}

#[derive(Debug, Deserialize)]
pub struct CatalogQuery {
    #[serde(default)]
    pub q: String,
}

#[derive(Debug, Serialize)]
pub struct HealthResponse {
    pub ok: bool,
    pub poller_fresh: bool,
    pub calls_today: u32,
}

fn check_api_auth(state: &AppState, headers: &HeaderMap) -> Result<(), (StatusCode, Json<Value>)> {
    let Some(ref expected) = state.api_token else {
        return Err((
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({"detail": "API disabled: BH_API_TOKEN is not set"})),
        ));
    };
    let got = headers
        .get(axum::http::header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let expected_hdr = format!("Bearer {expected}");
    if got != expected_hdr {
        return Err((
            StatusCode::UNAUTHORIZED,
            Json(json!({"detail": "bad or missing bearer token"})),
        ));
    }
    Ok(())
}

async fn healthz(State(state): State<AppState>) -> impl IntoResponse {
    let hb = state.store.last_heartbeat("poller").await.ok().flatten();
    let poller_fresh = hb.is_some();
    let calls_today = state.store.calls_today("ebay").await.unwrap_or(0);
    Json(HealthResponse {
        ok: true,
        poller_fresh,
        calls_today,
    })
}

async fn dashboard(State(state): State<AppState>) -> impl IntoResponse {
    let items = state.store.feed("deals").await.unwrap_or_default();
    let mut rows = String::new();
    for it in &items {
        let tier = it.tier.as_deref().unwrap_or("-");
        let score = it
            .score
            .map(|s| s.to_string())
            .unwrap_or_else(|| "-".to_string());
        let price = it
            .delivered_price
            .map(|d| format!("${d:.2}"))
            .unwrap_or_else(|| "?".to_string());
        rows.push_str(&format!(
            "<tr><td>{tier}</td><td>{score}</td><td>{price}</td><td>{}</td></tr>\n",
            it.headline
        ));
    }
    let html = format!(
        "<!doctype html><html><head><title>Bargain hunter</title></head><body>\
         <h1>Bargain hunter (Rust)</h1>\
         <p>Deals: {}</p>\
         <table><thead><tr><th>Tier</th><th>Score</th><th>Delivered</th><th>Headline</th></tr></thead>\
         <tbody>{rows}</tbody></table></body></html>",
        items.len()
    );
    Html(html)
}

async fn api_feed(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(q): Query<FeedQuery>,
) -> impl IntoResponse {
    if let Err(err) = check_api_auth(&state, &headers) {
        return err.into_response();
    }
    match state.store.feed(&q.show).await {
        Ok(items) => Json(json!({ "items": items })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "detail": e.to_string() })),
        )
            .into_response(),
    }
}

async fn api_searches(State(state): State<AppState>, headers: HeaderMap) -> impl IntoResponse {
    if let Err(err) = check_api_auth(&state, &headers) {
        return err.into_response();
    }
    match state.store.list_searches().await {
        Ok(searches) => Json(json!({ "searches": searches })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "detail": e.to_string() })),
        )
            .into_response(),
    }
}

async fn api_settings(State(state): State<AppState>, headers: HeaderMap) -> impl IntoResponse {
    if let Err(err) = check_api_auth(&state, &headers) {
        return err.into_response();
    }
    match state.store.load_settings().await {
        Ok(settings) => Json(json!({ "settings": settings })).into_response(),
        Err(e) => (
            StatusCode::INTERNAL_SERVER_ERROR,
            Json(json!({ "detail": e.to_string() })),
        )
            .into_response(),
    }
}

async fn api_overview(State(state): State<AppState>, headers: HeaderMap) -> impl IntoResponse {
    if let Err(err) = check_api_auth(&state, &headers) {
        return err.into_response();
    }
    let feed = state.store.feed("deals").await.unwrap_or_default();
    let searches = state.store.list_searches().await.unwrap_or_default();
    let calls_today = state.store.calls_today("ebay").await.unwrap_or(0);
    let poller_fresh = state
        .store
        .last_heartbeat("poller")
        .await
        .ok()
        .flatten()
        .is_some();
    Json(json!({
        "feed": feed,
        "searches": searches,
        "budget": { "calls_today": calls_today },
        "health": { "ok": true, "poller_fresh": poller_fresh }
    }))
    .into_response()
}

async fn api_catalog(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(q): Query<CatalogQuery>,
) -> impl IntoResponse {
    if let Err(err) = check_api_auth(&state, &headers) {
        return err.into_response();
    }
    let cat = Catalog::default_catalog();
    let (cpus, models) = cat.search(&q.q);
    Json(json!({
        "cpus": cpus,
        "models": models,
    }))
    .into_response()
}

pub fn build_router(state: AppState) -> Router {
    Router::new()
        .route("/", get(dashboard))
        .route("/healthz", get(healthz))
        .route("/api/v1/overview", get(api_overview))
        .route("/api/v1/feed", get(api_feed))
        .route("/api/v1/searches", get(api_searches))
        .route("/api/v1/settings", get(api_settings))
        .route("/api/v1/catalog", get(api_catalog))
        .with_state(state)
}
