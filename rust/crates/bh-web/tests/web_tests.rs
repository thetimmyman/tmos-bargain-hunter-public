//! Offline Axum web router tests.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use axum::body::Body;
use axum::http::{Request, StatusCode};
use bh_core::hardware::default_rescue_search;
use bh_core::settings::AppSettings;
use bh_engine::{FixtureSource, InMemoryNotifier, InMemoryStore, Source, Worker};
use bh_web::{AppState, build_router};
use serde_json::Value;
use tower::ServiceExt;

async fn seeded_store() -> Arc<InMemoryStore> {
    let store = Arc::new(InMemoryStore::new(
        AppSettings::default(),
        vec![default_rescue_search()],
    ));
    let notifier = Arc::new(InMemoryNotifier::new());
    let fixture = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../examples/demo-listings.json");
    let mut sources: HashMap<String, Arc<dyn Source>> = HashMap::new();
    sources.insert("ebay".to_string(), Arc::new(FixtureSource::new(fixture)));
    let worker = Worker::new(store.clone(), sources, notifier);
    worker.poll_once().await.expect("seed poll");
    store
}

#[tokio::test]
async fn healthz_and_dashboard_serve_offline() {
    let store = seeded_store().await;
    let app = build_router(AppState::new(store, Some("test-token".into())));

    let resp = app
        .clone()
        .oneshot(Request::builder().uri("/healthz").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let body = axum::body::to_bytes(resp.into_body(), usize::MAX).await.unwrap();
    let json: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(json["ok"], true);
    assert_eq!(json["poller_fresh"], true);

    let dash = app
        .oneshot(Request::builder().uri("/").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(dash.status(), StatusCode::OK);
    let html = String::from_utf8(
        axum::body::to_bytes(dash.into_body(), usize::MAX)
            .await
            .unwrap()
            .to_vec(),
    )
    .unwrap();
    assert!(html.contains("Bargain hunter (Rust)"));
    assert!(html.contains("Deals: 5"));
}

#[tokio::test]
async fn api_v1_auth_and_endpoints() {
    let store = seeded_store().await;

    // Unset token -> 503
    let app_no_tok = build_router(AppState::new(store.clone(), None));
    let r503 = app_no_tok
        .oneshot(Request::builder().uri("/api/v1/feed").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(r503.status(), StatusCode::SERVICE_UNAVAILABLE);

    let app = build_router(AppState::new(store, Some("secret123".into())));

    // Bad token -> 401
    let r401 = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/v1/feed")
                .header("Authorization", "Bearer wrong")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(r401.status(), StatusCode::UNAUTHORIZED);

    // Valid token -> 200 on feed, overview, catalog, searches, settings
    for uri in [
        "/api/v1/overview",
        "/api/v1/feed?show=deals",
        "/api/v1/feed?show=rejected",
        "/api/v1/searches",
        "/api/v1/settings",
        "/api/v1/catalog?q=5850u",
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(uri)
                    .header("Authorization", "Bearer secret123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::OK, "uri={uri}");
    }
}
