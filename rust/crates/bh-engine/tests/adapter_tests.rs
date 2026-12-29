//! Offline mock-HTTP tests for EbayBrowseClient & NtfyNotifier, plus an optional
//! PostgresStore integration test gated on `BH_TEST_DATABASE_URL`.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use axum::extract::{Path, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::IntoResponse;
use axum::routing::{get, post};
use axum::{Json, Router};
use bh_core::filter::SearchQuery;
use bh_core::hardware::default_rescue_search;
use bh_core::notify::AlertMessage;
use bh_engine::{
    EbayBrowseClient, EbayBrowseConfig, FixtureSource, InMemoryNotifier, Notifier, NtfyNotifier,
    NtfyPayload, PostgresStore, PostgresStoreConfig, Source, Store, Worker,
};
use serde_json::json;
use tokio::sync::Mutex;

async fn spawn_mock_server(app: Router) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind loopback port");
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });
    format!("http://{addr}")
}

fn test_ebay_config() -> EbayBrowseConfig {
    EbayBrowseConfig {
        client_id: "test-client-id".into(),
        client_secret: "test-client-secret".into(),
        environment: "sandbox".into(),
        marketplace: "EBAY_US".into(),
        buyer_postal: "98101".into(),
    }
}

#[derive(Default)]
struct EbayMockState {
    token_calls: AtomicUsize,
    search_calls: AtomicUsize,
    fail_first_search_401: bool,
    force_status: Option<u16>,
    retry_after: Option<String>,
    last_headers: Mutex<HashMap<String, String>>,
}

async fn mock_oauth_token(State(st): State<Arc<EbayMockState>>) -> impl IntoResponse {
    let n = st.token_calls.fetch_add(1, Ordering::SeqCst) + 1;
    (
        StatusCode::OK,
        Json(json!({
            "access_token": format!("tok-{n}"),
            "expires_in": 7200,
            "token_type": "Application Access Token"
        })),
    )
}

async fn mock_search(
    State(st): State<Arc<EbayMockState>>,
    headers: HeaderMap,
) -> impl IntoResponse {
    let call_num = st.search_calls.fetch_add(1, Ordering::SeqCst) + 1;
    {
        let mut map = st.last_headers.lock().await;
        map.clear();
        for (k, v) in &headers {
            if let Ok(val) = v.to_str() {
                map.insert(k.as_str().to_lowercase(), val.to_string());
            }
        }
    }

    if let Some(code) = st.force_status {
        let mut resp_headers = HeaderMap::new();
        if let Some(ref ra) = st.retry_after {
            resp_headers.insert("retry-after", ra.parse().unwrap());
        }
        let body = if code == 403 {
            json!({"errors": [{"errorId": 1100, "message": "Access denied to Browse API"}]})
        } else {
            json!({"errors": [{"errorId": 2001, "message": "Rate limit exceeded"}]})
        };
        return (
            StatusCode::from_u16(code).unwrap(),
            resp_headers,
            Json(body),
        )
            .into_response();
    }

    if st.fail_first_search_401 && call_num == 1 {
        return (
            StatusCode::UNAUTHORIZED,
            Json(json!({"errors": [{"errorId": 1001, "message": "Invalid access token"}]})),
        )
            .into_response();
    }

    (
        StatusCode::OK,
        Json(json!({
            "total": 2,
            "itemSummaries": [
                {
                    "itemId": "v1|111|0",
                    "title": "HP EliteBook 845 G8 Ryzen 7 5850U",
                    "itemWebUrl": "https://example.invalid/itm/111",
                    "price": {"value": "120.00", "currency": "USD"},
                    "shippingOptions": [{"shippingCost": {"value": "10.00", "currency": "USD"}}],
                    "buyingOptions": ["FIXED_PRICE"],
                    "condition": "Used",
                    "conditionId": "3000"
                },
                {
                    "itemId": "v1|222|0",
                    "title": "Ended laptop",
                    "itemWebUrl": "https://example.invalid/itm/222",
                    "price": {"value": "99.00", "currency": "USD"},
                    "buyingOptions": ["FIXED_PRICE"]
                }
            ]
        })),
    )
        .into_response()
}

async fn mock_get_item(Path(item_id): Path<String>) -> impl IntoResponse {
    if item_id.contains("222") {
        return (StatusCode::NOT_FOUND, Json(json!({}))).into_response();
    }
    if item_id.contains("oos") {
        return (
            StatusCode::OK,
            Json(json!({
                "itemId": item_id,
                "title": "Out of stock item",
                "estimatedAvailabilities": [{"estimatedAvailabilityStatus": "OUT_OF_STOCK"}]
            })),
        )
            .into_response();
    }
    (
        StatusCode::OK,
        Json(json!({
            "itemId": item_id,
            "title": "HP EliteBook 845 G8 Ryzen 7 5850U",
            "itemWebUrl": "https://example.invalid/itm/111",
            "price": {"value": "115.00", "currency": "USD"},
            "description": "<p>Powers on to BIOS.<br/>Cracked screen.</p>",
            "conditionDescription": "Screen cracked, boots fine",
            "localizedAspects": [
                {"name": "Processor", "value": "AMD Ryzen 7 PRO 5850U"},
                {"name": "RAM Size", "value": "16 GB"}
            ]
        })),
    )
        .into_response()
}

#[tokio::test]
async fn ebay_oauth_search_details_refresh_and_token_caching() {
    let state = Arc::new(EbayMockState::default());
    let app = Router::new()
        .route("/identity/v1/oauth2/token", post(mock_oauth_token))
        .route("/buy/browse/v1/item_summary/search", get(mock_search))
        .route("/buy/browse/v1/item/{item_id}", get(mock_get_item))
        .with_state(state.clone());

    let base_url = spawn_mock_server(app).await;
    let client = EbayBrowseClient::with_base_url(test_ebay_config(), &base_url);

    let query = SearchQuery {
        keywords: "ryzen".into(),
        limit: 50,
        ..SearchQuery::default()
    };
    let page = client.search(&query).await.expect("search succeeds");
    assert_eq!(page.calls, 1);
    assert_eq!(page.total, Some(2));
    assert_eq!(page.listings.len(), 2);

    // Verify headers sent to Browse API
    let hdrs = state.last_headers.lock().await.clone();
    assert_eq!(hdrs.get("authorization").map(String::as_str), Some("Bearer tok-1"));
    assert_eq!(
        hdrs.get("x-ebay-c-marketplace-id").map(String::as_str),
        Some("EBAY_US")
    );
    assert!(
        hdrs.get("x-ebay-c-enduserctx")
            .is_some_and(|v| v.starts_with("contextualLocation="))
    );

    // get_details: item 111 enriched, item 222 returns 404 and is skipped
    let (enriched, calls) = client
        .get_details(&page.listings)
        .await
        .expect("get_details succeeds");
    assert_eq!(calls, 2);
    assert_eq!(enriched.len(), 1);
    assert!(enriched[0].details_fetched);
    assert_eq!(
        enriched[0].description.as_deref(),
        Some("Powers on to BIOS.\nCracked screen.")
    );
    assert!(enriched[0].aspects.contains_key("Processor"));

    // refresh: OUT_OF_STOCK returns None
    let (oos, c_oos) = client.refresh("v1|oos|0").await.expect("refresh succeeds");
    assert_eq!(c_oos, 1);
    assert!(oos.is_none());

    // Token was cached across all 4 Browse calls (1 search + 2 get_details + 1 refresh)
    assert_eq!(state.token_calls.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn ebay_401_triggers_token_refresh_and_retry() {
    let state = Arc::new(EbayMockState {
        fail_first_search_401: true,
        ..EbayMockState::default()
    });
    let app = Router::new()
        .route("/identity/v1/oauth2/token", post(mock_oauth_token))
        .route("/buy/browse/v1/item_summary/search", get(mock_search))
        .with_state(state.clone());

    let base_url = spawn_mock_server(app).await;
    let client = EbayBrowseClient::with_base_url(test_ebay_config(), &base_url);

    let page = client
        .search(&SearchQuery {
            keywords: "ryzen".into(),
            limit: 10,
            ..SearchQuery::default()
        })
        .await
        .expect("401 should refresh token and succeed on retry");
    assert_eq!(page.listings.len(), 2);
    assert_eq!(state.token_calls.load(Ordering::SeqCst), 2);
    assert_eq!(state.search_calls.load(Ordering::SeqCst), 2);
    let hdrs = state.last_headers.lock().await.clone();
    assert_eq!(hdrs.get("authorization").map(String::as_str), Some("Bearer tok-2"));
}

#[tokio::test]
async fn ebay_429_respects_retry_after_and_is_retryable() {
    let state = Arc::new(EbayMockState {
        force_status: Some(429),
        retry_after: Some("120".into()),
        ..EbayMockState::default()
    });
    let app = Router::new()
        .route("/identity/v1/oauth2/token", post(mock_oauth_token))
        .route("/buy/browse/v1/item_summary/search", get(mock_search))
        .with_state(state);

    let base_url = spawn_mock_server(app).await;
    let client = EbayBrowseClient::with_base_url(test_ebay_config(), &base_url);

    let err = client
        .search(&SearchQuery::default())
        .await
        .expect_err("429 should error");
    assert!(!err.is_fatal());
    assert_eq!(err.retry_after(), Some(120.0));
}

#[tokio::test]
async fn ebay_403_is_fatal_with_error_detail() {
    let state = Arc::new(EbayMockState {
        force_status: Some(403),
        ..EbayMockState::default()
    });
    let app = Router::new()
        .route("/identity/v1/oauth2/token", post(mock_oauth_token))
        .route("/buy/browse/v1/item_summary/search", get(mock_search))
        .with_state(state);

    let base_url = spawn_mock_server(app).await;
    let client = EbayBrowseClient::with_base_url(test_ebay_config(), &base_url);

    let err = client
        .search(&SearchQuery::default())
        .await
        .expect_err("403 should error");
    assert!(err.is_fatal());
    assert!(err.to_string().contains("Access denied to Browse API"));
}

#[tokio::test]
async fn ntfy_notifier_delivers_json_payload_and_handles_errors() {
    #[derive(Default)]
    struct NtfyState {
        received: Mutex<Vec<(Option<String>, NtfyPayload)>>,
        fail: bool,
    }

    async fn mock_ntfy_post(
        State(st): State<Arc<NtfyState>>,
        headers: HeaderMap,
        Json(payload): Json<NtfyPayload>,
    ) -> impl IntoResponse {
        if st.fail {
            return (StatusCode::BAD_GATEWAY, "upstream unavailable").into_response();
        }
        let auth = headers
            .get("authorization")
            .and_then(|v| v.to_str().ok())
            .map(ToString::to_string);
        st.received.lock().await.push((auth, payload));
        (StatusCode::OK, Json(json!({"id": "msg-1"}))).into_response()
    }

    let ok_state = Arc::new(NtfyState::default());
    let ok_app = Router::new()
        .route("/", post(mock_ntfy_post))
        .with_state(ok_state.clone());
    let base_url = spawn_mock_server(ok_app).await;

    let ntfy_url = format!("ntfy+{base_url}/bargain-deals");
    let notifier = NtfyNotifier::from_url(&ntfy_url)
        .expect("parse ntfy+http URL")
        .with_token("secret-ntfy-token");

    let msg = AlertMessage {
        title: "DEAL FOUND — ThinkPad T14".into(),
        body: "$85.00 delivered".into(),
        url: "https://example.invalid/itm/99".into(),
        tier: Some("strong".into()),
    };
    notifier.deliver(42, &msg).await.expect("delivery succeeds");

    let got = ok_state.received.lock().await;
    assert_eq!(got.len(), 1);
    assert_eq!(got[0].0.as_deref(), Some("Bearer secret-ntfy-token"));
    assert_eq!(got[0].1.topic, "bargain-deals");
    assert_eq!(got[0].1.priority, 4);
    assert_eq!(got[0].1.tags, vec!["moneybag"]);
    assert_eq!(got[0].1.click, "https://example.invalid/itm/99");

    // Verify non-2xx surfaces as NotifyError::Delivery
    let err_state = Arc::new(NtfyState {
        fail: true,
        ..NtfyState::default()
    });
    let err_app = Router::new()
        .route("/", post(mock_ntfy_post))
        .with_state(err_state);
    let err_base = spawn_mock_server(err_app).await;
    let failing = NtfyNotifier::new(&err_base, "deals");
    let err = failing
        .deliver(43, &msg)
        .await
        .expect_err("502 should error");
    assert!(err.to_string().contains("502"));
}

#[tokio::test]
async fn postgres_store_live_smoke_when_env_set() {
    let Ok(db_url) = std::env::var("BH_TEST_DATABASE_URL") else {
        return;
    };
    if db_url.is_empty() {
        return;
    }

    let store = Arc::new(
        PostgresStore::connect(PostgresStoreConfig {
            database_url: db_url,
            max_connections: 4,
        })
        .await
        .expect("connect to ephemeral postgres"),
    );

    // Apply migrations 001..004 and verify idempotency.
    let applied_first = store.migrate().await.expect("first migrate");
    assert_eq!(applied_first, vec!["001", "002", "003", "004"]);
    let applied_second = store.migrate().await.expect("second migrate is no-op");
    assert!(applied_second.is_empty());

    // Verify settings override merge.
    sqlx::query("INSERT INTO settings (key, value) VALUES ('polling', '{\"daily_budget\": 3210}'::jsonb)")
        .execute(store.pool())
        .await
        .expect("insert settings override");
    let settings = store.load_settings().await.expect("load_settings");
    assert_eq!(settings.polling.daily_budget, 3210);

    // Seed default rescue search with a notification channel id.
    let mut search = default_rescue_search();
    search.notify_channel_ids = vec![1];
    let search_id = store.upsert_search(&search).await.expect("upsert_search");
    assert!(search_id > 0);
    let listed = store.list_searches().await.expect("list_searches");
    assert_eq!(listed.len(), 1);
    assert_eq!(listed[0].id, search_id);

    // Run Worker::poll_once against demo-listings.json using PostgresStore.
    let fixture = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../examples/demo-listings.json");
    let notifier = Arc::new(InMemoryNotifier::new());
    let mut sources: HashMap<String, Arc<dyn Source>> = HashMap::new();
    sources.insert("ebay".to_string(), Arc::new(FixtureSource::new(fixture)));
    let worker = Worker::new(store.clone(), sources, notifier.clone());

    let first = worker.poll_once().await.expect("first poll");
    assert_eq!(first.len(), 1);
    let (_, r1) = &first[0];
    assert_eq!(r1.items_seen, 8);
    assert_eq!(r1.new_items, 8);
    assert_eq!(r1.matches, 3);
    assert_eq!(r1.reviews, 2);
    assert_eq!(r1.rejects, 3);
    assert_eq!(r1.notified.len(), 3);
    assert_eq!(notifier.sent().len(), 3);
    assert!(store.calls_today("ebay").await.unwrap() >= 1);
    assert!(store.last_heartbeat("poller").await.unwrap().is_some());

    // Second poll: deduped (0 new items, 0 duplicate notifications).
    let second = worker.poll_once().await.expect("second poll");
    let (_, r2) = &second[0];
    assert_eq!(r2.new_items, 0);
    assert_eq!(r2.notified.len(), 0);
    assert_eq!(notifier.sent().len(), 3);

    // Verify feed, hiding, and ended status.
    let deals = store.feed("deals").await.expect("feed deals");
    assert_eq!(deals.len(), 5);
    let rejected = store.feed("rejected").await.expect("feed rejected");
    assert_eq!(rejected.len(), 3);

    let top_id = deals[0].listing_id;
    assert!(!store.is_hidden(top_id).await.unwrap());
    store.set_hidden(top_id, true).await.unwrap();
    assert!(store.is_hidden(top_id).await.unwrap());
    assert_eq!(store.feed("deals").await.unwrap().len(), 4);
    assert_eq!(store.feed("hidden").await.unwrap().len(), 1);

    store.mark_ended(top_id).await.unwrap();
    assert_eq!(store.feed("hidden").await.unwrap().len(), 0);

    // Verify notifications.latency_ms (bigint column from migration 004) was recorded.
    let sent_with_latency: (i64,) = sqlx::query_as(
        "SELECT count(*) FROM notifications WHERE status = 'sent' AND latency_ms IS NOT NULL",
    )
    .fetch_one(store.pool())
    .await
    .expect("query notifications");
    assert_eq!(sent_with_latency.0, 3);
}
