//! Offline engine, worker, store, and notifier integration tests.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use bh_core::hardware::default_rescue_search;
use bh_core::notify::AlertMessage;
use bh_core::settings::AppSettings;
use bh_engine::{
    EbayBrowseClient, EbayBrowseConfig, FixtureSource, InMemoryNotifier, InMemoryStore,
    NtfyNotifier, Source, Store, Worker,
};

fn demo_fixture() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../../examples/demo-listings.json")
}

#[tokio::test]
async fn worker_poll_once_and_dedupe_against_demo_fixture() {
    let mut search = default_rescue_search();
    search.notify_channel_ids = vec![1];
    let store = Arc::new(InMemoryStore::new(AppSettings::default(), vec![search]));
    let notifier = Arc::new(InMemoryNotifier::new());
    let mut sources: HashMap<String, Arc<dyn Source>> = HashMap::new();
    sources.insert(
        "ebay".to_string(),
        Arc::new(FixtureSource::new(demo_fixture())),
    );

    let worker = Worker::new(store.clone(), sources, notifier.clone());

    // First poll: sees all 8 Ryzen items matching keywords="ryzen" in demo-listings.json
    let first = worker.poll_once().await.expect("first poll succeeds");
    assert_eq!(first.len(), 1);
    let (_, r1) = &first[0];
    assert_eq!(r1.items_seen, 8);
    assert_eq!(r1.new_items, 8);
    assert_eq!(r1.matches, 3); // 001 (strong), 002 (strong), 009 (strong/auction)
    assert_eq!(r1.reviews, 2); // 003 (untested), 006 (best offer over cap)
    assert_eq!(r1.rejects, 3); // 004 (4 cores), 005 (liquid), 008 (BIOS locked)
    assert_eq!(r1.notified.len(), 3);
    assert_eq!(notifier.sent().len(), 3);
    assert!(store.last_heartbeat("poller").await.unwrap().is_some());

    // Second poll: all items already evaluated at revision; 0 new items, 0 duplicate alerts
    let second = worker.poll_once().await.expect("second poll succeeds");
    let (_, r2) = &second[0];
    assert_eq!(r2.new_items, 0);
    assert_eq!(r2.notified.len(), 0);
    assert_eq!(notifier.sent().len(), 3);

    // Feed shows the 5 non-rejected deals and 3 rejected items
    let deals = store.feed("deals").await.unwrap();
    assert_eq!(deals.len(), 5);
    let rejected = store.feed("rejected").await.unwrap();
    assert_eq!(rejected.len(), 3);

    // Hiding a listing moves it out of deals and into hidden
    let top_id = deals[0].listing_id;
    store.set_hidden(top_id, true).await.unwrap();
    assert_eq!(store.feed("deals").await.unwrap().len(), 4);
    assert_eq!(store.feed("hidden").await.unwrap().len(), 1);
}

#[tokio::test]
async fn ebay_client_skeleton_never_makes_live_calls() {
    let client = EbayBrowseClient::new(EbayBrowseConfig {
        client_id: String::new(),
        client_secret: String::new(),
        environment: "production".into(),
        marketplace: "EBAY_US".into(),
        buyer_postal: String::new(),
    });
    assert!(!client.configured());
    let err = client
        .search(&bh_core::filter::SearchQuery::default())
        .await
        .unwrap_err();
    assert!(err.is_fatal());
}

#[test]
fn ntfy_payload_builder_matches_priorities_and_tags() {
    let ntfy = NtfyNotifier::new("http://127.0.0.1:8080", "deals");
    let msg = AlertMessage {
        title: "EXCEPTIONAL DEAL — HP EliteBook 845 G8".into(),
        body: "$60.00 delivered".into(),
        url: "https://example.invalid/itm/1".into(),
        tier: Some("exceptional".into()),
    };
    let payload = ntfy.build_payload(&msg);
    assert_eq!(payload.topic, "deals");
    assert_eq!(payload.priority, 5);
    assert_eq!(payload.tags, vec!["rotating_light", "moneybag"]);
    assert_eq!(payload.actions.len(), 1);
}
