//! Comprehensive unit & parity tests mirroring Python's test_catalog.py,
//! test_damage.py, test_hardware_evaluator.py, test_scoring_scheduler.py,
//! test_ebay.py, and examples/demo-listings.json.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};

use bh_core::catalog::{Catalog, cpu_keys};
use bh_core::damage;
use bh_core::ebay::{apply_item_detail, build_filter, parse_summary};
use bh_core::filter::{Evaluator, SearchQuery, SearchSpec, generic_filter};
use bh_core::fixture::{FixtureReader, entry_to_listing, keyword_match};
use bh_core::hardware::{HardwareEvaluator, default_rescue_search};
use bh_core::models::{Decision, Evaluation, Listing};
use bh_core::notify::{compose, passes_threshold};
use bh_core::scheduler::{SearchCadence, budget_scale, next_interval, pace_factor};
use bh_core::scoring::{combine, value_score};
use bh_core::settings::AppSettings;
use chrono::Datelike;
use indexmap::IndexMap;
use regex::Regex;
use rust_decimal::Decimal;
use rust_decimal::prelude::ToPrimitive;
use serde_json::{Value, json};

static NEXT_ID: AtomicU64 = AtomicU64::new(900_000_000_001);

fn make_listing(title: &str, price: Option<f64>, ship: Option<f64>) -> Listing {
    let n = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    Listing {
        source: "ebay".to_string(),
        source_item_id: format!("v1|{n}|0"),
        title: title.to_string(),
        url: format!("https://example.invalid/itm/{n}"),
        price: price.and_then(Decimal::from_f64_retain),
        currency: "USD".to_string(),
        shipping_cost: ship.and_then(Decimal::from_f64_retain),
        shipping_known: ship.is_some(),
        buying_options: vec!["FIXED_PRICE".to_string()],
        condition: Some("For parts or not working".to_string()),
        condition_id: Some("7000".to_string()),
        seller_feedback_pct: Some(Decimal::new(995, 1)),
        seller_feedback_score: Some(1200),
        location_country: Some("US".to_string()),
        ..Listing::default()
    }
}

fn hw_search() -> SearchSpec {
    let hw = HardwareEvaluator::new();
    SearchSpec {
        id: 1,
        name: "High-Core Laptop Rescue — Under $100".to_string(),
        keywords: "ryzen".to_string(),
        evaluator: "hardware".to_string(),
        max_delivered_price: Some(Decimal::new(9999, 2)),
        listing_types: vec![
            "FIXED_PRICE".to_string(),
            "BEST_OFFER".to_string(),
            "AUCTION".to_string(),
        ],
        item_location_country: Some("US".to_string()),
        requirements: hw.default_requirements(),
        ..SearchSpec::default()
    }
}

fn strong_search(category_ids: &[&str]) -> SearchSpec {
    let mut s = hw_search();
    s.name = "Strong CPU, 2 slots".to_string();
    s.max_delivered_price = Some(Decimal::new(20000, 2));
    s.category_ids = category_ids.iter().map(|c| c.to_string()).collect();
    s.requirements.insert("min_cores".into(), json!(8));
    s.requirements.insert("preferred_cores".into(), json!(12));
    s.requirements.insert("min_ram_slots".into(), json!(2));
    s
}

enum StageResult {
    Filtered(String),
    Quick(Evaluation),
    Full(Evaluation),
}

fn run_eval(listing: &Listing, search: &SearchSpec) -> StageResult {
    let hw = HardwareEvaluator::new();
    let settings = AppSettings::default();
    if let Some(reason) = generic_filter(listing, search) {
        return StageResult::Filtered(reason);
    }
    if let Some(q) = hw.quick(listing, search, &settings) {
        return StageResult::Quick(q);
    }
    StageResult::Full(hw.evaluate(listing, search, &settings))
}

// ---- Catalog tests (test_catalog.py) ----

#[test]
fn catalog_every_verified_entry_cites_source_and_date() {
    let cat = Catalog::default_catalog();
    let date_re = Regex::new(r"^\d{4}-\d{2}-\d{2}$").unwrap();
    for c in &cat.cpus {
        if c.verification == "verified" {
            assert!(c.source_url.starts_with("http"), "{}", c.sku);
            assert!(date_re.is_match(&c.verified_on), "{}", c.sku);
        }
    }
    for m in &cat.models {
        if m.verification == "verified" {
            assert!(m.source_url.starts_with("http"), "{}", m.model);
            assert!(date_re.is_match(&m.verified_on), "{}", m.model);
        }
    }
}

#[test]
fn catalog_cpu_specs_are_internally_consistent() {
    let cat = Catalog::default_catalog();
    let skus: HashSet<&str> = cat.cpus.iter().map(|c| c.sku.as_str()).collect();
    assert_eq!(skus.len(), cat.cpus.len());
    for c in &cat.cpus {
        assert!(2 <= c.cores && c.cores <= c.threads && c.threads <= 2 * c.cores, "{}", c.sku);
        if let Some(p) = c.p_cores {
            assert_eq!(p + c.e_cores.unwrap_or(0), c.cores, "{}", c.sku);
        }
    }
}

#[test]
fn catalog_cpu_keys_extraction() {
    let cases: &[(&str, &[&str])] = &[
        ("HP EliteBook 845 G8 AMD Ryzen 7 PRO 5850U 16GB", &["5850u"]),
        ("Dell Latitude i7-10850H 6-core", &["10850h"]),
        ("ThinkPad Core i5 1245U", &["1245u"]),
        ("Ryzen 5 4650U / Ryzen 7 4750U board", &["4650u", "4750u"]),
        ("laptop no cpu info", &[]),
    ];
    for &(text, expected) in cases {
        let got = cpu_keys(text);
        let exp: Vec<String> = expected.iter().map(|s| s.to_string()).collect();
        assert_eq!(got, exp, "text={text}");
    }
}

#[test]
fn catalog_pro_variant_chosen_only_when_text_says_pro() {
    let cat = Catalog::default_catalog();
    let pro = cat.resolve_cpu("5650u", "Ryzen 5 PRO 5650U").unwrap();
    let plain = cat.resolve_cpu("5650u", "Ryzen 5 5650U").unwrap();
    assert!(pro.sku.contains("PRO"));
    assert_eq!(pro.cores, 6);
    assert_eq!(plain.cores, 6);
}

#[test]
fn catalog_vendor_specific_model_alias_respects_vendor() {
    let cat = Catalog::default_catalog();
    let m = cat
        .match_model("Lenovo ThinkPad L14 Gen 2 AMD Ryzen 5 PRO 5650U")
        .unwrap();
    assert!(m.model.contains("L14 Gen 2"));
    assert_eq!(m.memory_slots, Some(2));
    assert_eq!(m.max_memory_gb, Some(64));
    assert!(cat.match_model("Lenovo ThinkPad L14 Gen 2 Intel Core i5-1135G7").is_none());
}

#[test]
fn catalog_soldered_memory_is_labelled_and_qualifying_sorted() {
    let cat = Catalog::default_catalog();
    let t14 = cat.models.iter().find(|m| m.model.contains("T14 Gen 1")).unwrap();
    assert_eq!(t14.memory_slots, Some(1));
    assert!(t14.soldered_label().ends_with("GB soldered"));

    let qs = cat.qualifying_cpus(8, Some("AMD"));
    assert!(!qs.is_empty());
    assert!(qs.iter().all(|c| c.cores >= 8 && c.vendor == "AMD"));
}

// ---- Damage tests (test_damage.py) ----

#[test]
fn damage_defects_and_negation() {
    let cases: &[(&str, &[&str])] = &[
        ("Cracked screen, powers on and boots to BIOS", &["broken_screen"]),
        ("liquid damage, does not power on", &["liquid_damage", "no_power"]),
        ("No liquid damage. Missing SSD and charger.", &["missing_ssd", "missing_charger"]),
        ("Broken hinge, battery will not hold a charge", &["damaged_hinge", "battery_issue"]),
        ("BIOS password locked", &["bios_locked"]),
        ("Excellent condition, works great", &[]),
    ];
    for &(text, expected) in cases {
        let got: HashSet<String> = damage::scan(text, "").defects.keys().cloned().collect();
        let exp: HashSet<String> = expected.iter().map(|s| s.to_string()).collect();
        assert_eq!(got, exp, "text={text}");
    }
}

#[test]
fn damage_functionality_and_dead_battery() {
    let cases = [
        ("For parts. Powers on, boots to BIOS. Cracked screen.", "claimed_working"),
        ("Untested, sold as-is", "unknown"),
        ("Liquid damage, no power", "claimed_broken"),
        ("Dead battery but tested working on AC", "claimed_working"),
    ];
    for (text, expected) in cases {
        assert_eq!(damage::scan(text, "").functionality(), expected, "text={text}");
    }
    let ev = damage::scan("dead battery, otherwise tested working", "");
    assert!(!ev.defects.contains_key("no_power"));
    assert!(ev.defects.contains_key("battery_issue"));
}

#[test]
fn damage_part_only_and_intermittent() {
    let part_cases = [
        ("Keyboard for HP EliteBook 845 G8", true),
        ("LCD screen assembly HP 845 G7", true),
        ("Charger for Lenovo ThinkPad L14", true),
        ("HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts or repair", false),
        ("Lenovo ThinkPad L14 Gen 2 16GB RAM for parts", false),
        ("MSI Heatsink And Fans For R7 5800H DELTA 15 A5EFK-097US", true),
        ("Cooler fan and heatsink for Dell G15 5515", true),
        ("Replacement fans for HP EliteBook 845 G8", true),
        ("Lenovo ThinkPad T15 P15s i7-10875H 16GB RAM and 512GB SSD for parts", false),
    ];
    for (title, is_part) in part_cases {
        assert_eq!(damage::scan("", title).part_only.is_some(), is_part, "title={title}");
    }
    for text in [
        "Reboots on its own, otherwise tested working",
        "Restarts constantly, sold as is",
    ] {
        assert!(damage::scan(text, "").defects.contains_key("intermittent"));
    }
}

// ---- Hardware evaluator tests (test_hardware_evaluator.py) ----

#[test]
fn hw_eight_core_cracked_screen_is_verified_deal() {
    let mut l = make_listing(
        "HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen for parts",
        Some(55.0),
        Some(12.0),
    );
    l.description = Some("Powers on and boots to BIOS. Cracked LCD. No SSD, no charger.".into());
    l.details_fetched = true;
    let StageResult::Full(ev) = run_eval(&l, &hw_search()) else {
        panic!("expected full evaluation");
    };
    assert_eq!(ev.decision, Decision::Match);
    assert!(matches!(ev.tier.as_deref(), Some("strong" | "exceptional")));
    let cores = ev.finding("cpu_cores").unwrap();
    assert_eq!(cores.value, json!("8C/16T"));
    assert_eq!(cores.provenance, "verified");
    assert_eq!(ev.finding("cpu_sku").unwrap().provenance, "seller");
    assert_eq!(ev.finding("ram_slots").unwrap().value, json!(2));
    assert_eq!(ev.finding("ram_max").unwrap().value, json!("64 GB"));
    assert!(ev.max_offer.unwrap() > 0.0);
    let keys: HashSet<&str> = ev.score_factors.iter().map(|f| f.key.as_str()).collect();
    assert_eq!(
        keys,
        HashSet::from(["value", "compute", "repair_risk", "cluster", "confidence"])
    );
}

#[test]
fn hw_four_core_and_liquid_and_untested_and_inferred() {
    let l4 = make_listing("HP ProBook 445 G7 Ryzen 3 4300U for parts", Some(40.0), Some(10.0));
    match run_eval(&l4, &hw_search()) {
        StageResult::Quick(ev) => {
            assert_eq!(ev.decision, Decision::Reject);
            assert!(ev.reject_reason.unwrap().contains("cores"));
        }
        _ => panic!("expected quick reject"),
    }

    let mut l_liq = make_listing("ThinkPad L14 Gen 2 AMD Ryzen 5 PRO 5650U", Some(50.0), Some(10.0));
    l_liq.description = Some("Liquid damage on keyboard, does not power on.".into());
    l_liq.details_fetched = true;
    let StageResult::Full(ev_liq) = run_eval(&l_liq, &hw_search()) else {
        panic!("expected full");
    };
    assert_eq!(ev_liq.decision, Decision::Reject);
    assert!(ev_liq.reject_reason.unwrap().to_lowercase().contains("liquid"));

    let mut l_unt = make_listing("Lenovo ThinkPad L14 Gen 1 AMD Ryzen 7 PRO 4750U untested", Some(60.0), Some(10.0));
    l_unt.description = Some("Untested, sold as-is.".into());
    l_unt.details_fetched = true;
    let StageResult::Full(ev_unt) = run_eval(&l_unt, &hw_search()) else {
        panic!("expected full");
    };
    assert_eq!(ev_unt.decision, Decision::Review);
    assert_eq!(ev_unt.tier.as_deref(), Some("review"));
    assert!(ev_unt.flags.iter().any(|f| f.contains("functionality")));

    let mut l_inf = make_listing("HP EliteBook 845 G8 AMD Ryzen 7 laptop for parts", Some(60.0), Some(10.0));
    l_inf.description = Some("Powers on.".into());
    l_inf.details_fetched = true;
    let StageResult::Full(ev_inf) = run_eval(&l_inf, &hw_search()) else {
        panic!("expected full");
    };
    assert_eq!(ev_inf.decision, Decision::Review);
    assert!(matches!(ev_inf.finding("cpu_sku").unwrap().provenance.as_str(), "inferred" | "unknown"));
    assert!(ev_inf.finding("cpu_cores").is_none_or(|c| c.provenance != "verified"));
}

#[test]
fn hw_budget_best_offer_part_and_shipping() {
    let l_over = make_listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U", Some(95.0), Some(15.0));
    match run_eval(&l_over, &hw_search()) {
        StageResult::Filtered(reason) => assert!(reason.contains("delivered")),
        _ => panic!("expected filtered"),
    }

    let mut l_bo = make_listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U powers on", Some(99.0), Some(10.0));
    l_bo.buying_options = vec!["FIXED_PRICE".into(), "BEST_OFFER".into()];
    l_bo.description = Some("Powers on, boots.".into());
    l_bo.details_fetched = true;
    let StageResult::Full(ev_bo) = run_eval(&l_bo, &hw_search()) else {
        panic!("expected full");
    };
    assert_eq!(ev_bo.decision, Decision::Review);
    assert!(ev_bo.flags.iter().any(|f| f.contains("Best Offer")));

    let l_part = make_listing("Keyboard for HP EliteBook 845 G8", Some(20.0), Some(5.0));
    assert!(matches!(run_eval(&l_part, &hw_search()), StageResult::Quick(ev) if ev.decision == Decision::Reject));

    let mut l_ship = make_listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U powers on", Some(60.0), None);
    l_ship.description = Some("Powers on.".into());
    l_ship.details_fetched = true;
    let StageResult::Full(ev_ship) = run_eval(&l_ship, &hw_search()) else {
        panic!("expected full");
    };
    assert!(ev_ship.flags.iter().any(|f| f.contains("shipping")));
}

#[test]
fn hw_ram_ceilings_soldered_and_slots() {
    let mut l16 = make_listing("HP ProBook 445 G7 Ryzen 7 4700U powers on", Some(60.0), Some(10.0));
    l16.description = Some("Powers on.".into());
    l16.details_fetched = true;
    let StageResult::Full(ev16) = run_eval(&l16, &hw_search()) else { panic!() };
    assert_eq!(ev16.decision, Decision::Reject);
    assert!(ev16.reject_reason.unwrap().contains("16 GB"));

    // Latitude 7410 soldered-only cases
    let mut l7410_16 = make_listing("Dell Latitude 7410 i7-10810U laptop", Some(60.0), Some(10.0));
    l7410_16.description = Some("Powers on, boots to BIOS. Cracked screen.".into());
    l7410_16.details_fetched = true;
    l7410_16.aspects.insert("RAM Size".into(), vec!["16 GB".into()]);
    let StageResult::Full(ev_s16) = run_eval(&l7410_16, &hw_search()) else { panic!() };
    assert_eq!(ev_s16.decision, Decision::Reject);
    assert!(ev_s16.reject_reason.as_deref().unwrap().contains("soldered"));
    assert_eq!(ev_s16.finding("ram_installed").unwrap().value, json!("16 GB"));

    let mut l7410_32 = make_listing("Dell Latitude 7410 i7-10810U 32GB RAM laptop", Some(60.0), Some(10.0));
    l7410_32.description = Some("Powers on, boots to BIOS. Cracked screen.".into());
    l7410_32.details_fetched = true;
    let StageResult::Full(ev_s32) = run_eval(&l7410_32, &hw_search()) else { panic!() };
    assert_eq!(ev_s32.decision, Decision::Match);

    let mut l7410_unk = make_listing("Dell Latitude 7410 i7-10810U laptop", Some(60.0), Some(10.0));
    l7410_unk.description = Some("Powers on, boots to BIOS. Cracked screen.".into());
    l7410_unk.details_fetched = true;
    let StageResult::Full(ev_sunk) = run_eval(&l7410_unk, &hw_search()) else { panic!() };
    assert_eq!(ev_sunk.decision, Decision::Review);
    assert!(ev_sunk.flags.iter().any(|f| f.contains("soldered")));

    // Bare board sold with memory -> rejected when min_ram_slots = 2
    let mut l_board = make_listing(
        "ASUS ZenBook UM425Q AMD RYZEN 7 5800HS Motherboard 16GB HQ3120GZ72000 as is",
        Some(75.0),
        Some(0.0),
    );
    l_board.condition_description = Some("Motherboard boots, battery connector is broken/missing.".into());
    l_board.details_fetched = true;
    match run_eval(&l_board, &strong_search(&[])) {
        StageResult::Quick(ev) | StageResult::Full(ev) => {
            assert_eq!(ev.decision, Decision::Reject);
            assert!(ev.reject_reason.unwrap().contains("soldered"));
        }
        StageResult::Filtered(_) => panic!("unexpected filter"),
    }

    // GPU memory or fitted SODIMM is NOT read as soldered
    for title in [
        "YD3W1 Dell Core i7-12700H RTX 3050 Ti 4GB Motherboard",
        "RAZER BLADE 15 RYZEN 9 6900HX RTX3060 6GB MOTHERBOARD",
        "Asus G713QE AMD 9 5900HX Motherboard 3050TI 4GB AS IS",
        "DELL PRECISION 3561 MOTHERBOARD i7 11850H NVIDIA T600 4GB",
        "Laptop Motherboard Ryzen 7 5800H with 16GB RAM installed",
        "Laptop Motherboard Ryzen 7 5800H w/ 2x8GB DDR4 SODIMM",
    ] {
        let mut l = make_listing(title, Some(90.0), Some(10.0));
        l.description = Some("Tested, boots to BIOS.".into());
        l.details_fetched = true;
        if let StageResult::Quick(ev) | StageResult::Full(ev) = run_eval(&l, &strong_search(&[])) {
            assert!(
                !ev.reject_reason.as_deref().unwrap_or("").contains("soldered"),
                "title={title}"
            );
        }
    }
}

#[test]
fn hw_auction_cap_and_best_offer_cents_rounding() {
    let mut l_auc = make_listing(
        "HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen for parts",
        None,
        None,
    );
    l_auc.description = Some("Powers on and boots to BIOS. Cracked LCD. No SSD, no charger.".into());
    l_auc.buying_options = vec!["AUCTION".into()];
    l_auc.current_bid = Some(Decimal::new(999, 2));
    l_auc.bid_count = Some(1);
    let StageResult::Full(ev_auc) = run_eval(&l_auc, &hw_search()) else { panic!() };
    assert_eq!(ev_auc.decision, Decision::Match);
    assert_eq!(ev_auc.tier.as_deref(), Some("strong"));
    assert!(ev_auc.flags.iter().any(|f| f.contains("auction")));

    let mut l_bin = make_listing(
        "HP EliteBook 845 G8 Ryzen 7 PRO 5850U cracked screen for parts",
        Some(30.0),
        Some(0.0),
    );
    l_bin.description = Some("Powers on and boots to BIOS. Cracked LCD.".into());
    l_bin.details_fetched = true;
    let StageResult::Full(ev_bin) = run_eval(&l_bin, &hw_search()) else { panic!() };
    assert_eq!(ev_bin.tier.as_deref(), Some("exceptional"));
    assert!(!ev_bin.flags.iter().any(|f| f.contains("auction")));

    let mut l_119 = make_listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts", Some(119.99), Some(0.0));
    l_119.buying_options = vec!["FIXED_PRICE".into(), "BEST_OFFER".into()];
    assert!(generic_filter(&l_119, &hw_search()).is_none());

    let mut l_120 = make_listing("HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts", Some(120.00), Some(0.0));
    l_120.buying_options = vec!["FIXED_PRICE".into(), "BEST_OFFER".into()];
    assert_eq!(
        generic_filter(&l_120, &hw_search()).as_deref(),
        Some("delivered $120.00 exceeds $119.99")
    );
}

// ---- Scoring & scheduler tests (test_scoring_scheduler.py) ----

#[test]
fn scoring_and_scheduler_parity() {
    assert_eq!(value_score(50.0, 100.0), 100.0);
    assert_eq!(value_score(120.0, 100.0), 0.0);
    let mid = value_score(85.0, 100.0);
    assert!(mid > 0.0 && mid < 100.0);

    let s = AppSettings::default();
    let make_ev = |decision: Decision| {
        let mut ev = Evaluation::new(decision);
        ev.expected_value = Some(200.0);
        let mut scores = IndexMap::new();
        for k in ["value", "compute", "repair_risk", "cluster", "confidence"] {
            scores.insert(k.to_string(), 90.0);
        }
        ev.scores = scores;
        ev
    };
    assert_eq!(combine(make_ev(Decision::Match), &s, Some(100.0), false).tier.as_deref(), Some("exceptional"));
    assert_eq!(combine(make_ev(Decision::Match), &s, Some(190.0), false).tier.as_deref(), Some("strong"));
    assert_eq!(combine(make_ev(Decision::Review), &s, Some(50.0), false).tier.as_deref(), Some("review"));
    let rej = combine(make_ev(Decision::Reject), &s, Some(50.0), false);
    assert!(rej.tier.is_none());
    assert_eq!(rej.score_factors.len(), 5);

    let searches = vec![SearchCadence::new(1, 60, 1), SearchCadence::new(2, 60, 3)];
    let scale = budget_scale(&searches, 1440.0);
    let used: f64 = searches
        .iter()
        .map(|sc| 86400.0 / (sc.poll_interval_s as f64 * scale[&sc.id]))
        .sum();
    assert!((used - 1440.0).abs() < 2.0);
    assert!(scale[&1] < scale[&2]);

    assert_eq!(pace_factor(100, 1000.0, 0.5), 1.0);
    assert!(pace_factor(800, 1000.0, 0.25) > 1.0);
    assert!(pace_factor(1000, 1000.0, 0.5).is_infinite());

    let base = SearchCadence::new(1, 120, 2);
    assert_eq!(next_interval(&base, 1.0, 1.0, true, 3600, 60), 120.0);
    let mut err = SearchCadence::new(1, 120, 2);
    err.consecutive_errors = 3;
    assert_eq!(next_interval(&err, 1.0, 1.0, true, 3600, 60), 960.0);
    err.consecutive_errors = 10;
    assert_eq!(next_interval(&err, 1.0, 1.0, true, 3600, 60), 3600.0);
    let mut quiet = SearchCadence::new(1, 600, 3);
    quiet.quiet_runs = 9;
    assert_eq!(next_interval(&quiet, 1.0, 1.0, true, 3600, 60), 1200.0);
    assert_eq!(next_interval(&quiet, 1.0, 1.0, false, 3600, 60), 600.0);
}

// ---- eBay parser & filter tests (test_ebay.py) ----

#[test]
fn ebay_parse_summary_detail_and_filter() {
    let summary: Value = json!({
        "itemId": "v1|900000000101|0",
        "title": "HP EliteBook 845 G8 Ryzen 7 PRO 5850U for parts",
        "price": {"value": "55.00", "currency": "USD"},
        "buyingOptions": ["FIXED_PRICE", "BEST_OFFER"],
        "condition": "For parts or not working",
        "conditionId": "7000",
        "shippingOptions": [{"shippingCostType": "FIXED", "shippingCost": {"value": "12.50", "currency": "USD"}}],
        "itemWebUrl": "https://example.invalid/itm/900000000101",
        "itemCreationDate": "2026-10-08T22:00:00.000Z",
        "seller": {"username": "synthetic_seller", "feedbackPercentage": "99.8", "feedbackScore": 512},
        "itemLocation": {"country": "US", "postalCode": "981**"},
        "categories": [{"categoryId": "177"}],
    });
    let l = parse_summary(&summary);
    assert_eq!(l.delivered_price().unwrap().to_f64().unwrap(), 67.5);
    assert!(l.shipping_known);
    assert_eq!(l.category_ids, vec!["177"]);
    assert_eq!(l.item_created_at.unwrap().year(), 2026);

    let detail = json!({
        "itemId": "v1|900000000101|0",
        "description": "<p>Powers on. <b>Cracked</b> screen.</p>",
        "localizedAspects": [{"name": "Processor", "value": "AMD Ryzen 7 PRO 5850U"}]
    });
    let enriched = apply_item_detail(l, &detail);
    assert!(enriched.details_fetched);
    assert!(enriched.description.as_deref().unwrap().contains("Cracked screen"));
    assert_eq!(enriched.aspects.get("Processor").unwrap(), &vec!["AMD Ryzen 7 PRO 5850U".to_string()]);

    let mut extra = HashMap::new();
    extra.insert("delivery_country".to_string(), "US".to_string());
    let q = SearchQuery {
        keywords: "ryzen".into(),
        listing_types: vec!["FIXED_PRICE".into(), "AUCTION".into()],
        condition_ids: vec!["7000".into()],
        max_price: Some(119.99),
        item_location_country: Some("US".into()),
        extra,
        ..SearchQuery::default()
    };
    assert_eq!(
        build_filter(&q),
        "price:[..119.99],priceCurrency:USD,buyingOptions:{FIXED_PRICE|AUCTION},conditionIds:{7000},itemLocationCountry:US,deliveryCountry:US"
    );
}

// ---- Demo fixture full parity test (examples/demo-listings.json) ----

#[test]
fn demo_listings_exact_parity_with_python() {
    let fixture_path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../examples/demo-listings.json");
    let reader = FixtureReader::new(&fixture_path);
    let entries = reader.load_entries().expect("load demo-listings.json");
    assert_eq!(entries.len(), 10);

    let hw = HardwareEvaluator::new();
    let search = default_rescue_search();
    let settings = AppSettings::default();

    type ExpectedDemo = (
        &'static str,
        &'static str,
        Decision,
        Option<&'static str>,
        Option<i64>,
        Option<f64>,
        Option<f64>,
    );
    // Expected exact outcomes verified against Python
    let expected: &[ExpectedDemo] = &[
        ("v1|900000100001|0", "full", Decision::Match, Some("strong"), Some(86), Some(83.44), Some(70.92)),
        ("v1|900000100002|0", "full", Decision::Match, Some("strong"), Some(68), Some(74.68), Some(63.48)),
        ("v1|900000100003|0", "full", Decision::Review, Some("review"), Some(58), Some(59.1), Some(50.24)),
        ("v1|900000100004|0", "quick", Decision::Reject, None, None, None, None),
        ("v1|900000100005|0", "quick", Decision::Reject, None, None, None, None),
        ("v1|900000100006|0", "full", Decision::Review, Some("review"), Some(76), Some(123.55), Some(99.99)),
        ("v1|900000100007|0", "quick", Decision::Reject, None, None, None, None),
        ("v1|900000100008|0", "full", Decision::Reject, None, Some(0), None, None),
        ("v1|900000100009|0", "full", Decision::Match, Some("strong"), Some(96), Some(118.44), Some(99.99)),
        ("v1|900000100010|0", "full", Decision::Match, Some("review"), Some(58), Some(71.43), Some(60.71)),
    ];

    for (entry, &(item_id, exp_stage, exp_dec, exp_tier, exp_score, exp_ev, exp_mo)) in
        entries.iter().zip(expected.iter())
    {
        let summary_l = entry_to_listing(entry, false);
        assert_eq!(summary_l.source_item_id, item_id);
        assert!(generic_filter(&summary_l, &search).is_none());
        if let Some(q) = hw.quick(&summary_l, &search, &settings) {
            assert_eq!(exp_stage, "quick", "item={item_id}");
            assert_eq!(q.decision, exp_dec, "item={item_id}");
            continue;
        }
        assert_eq!(exp_stage, "full", "item={item_id}");
        let full_l = entry_to_listing(entry, true);
        let ev = hw.evaluate(&full_l, &search, &settings);
        assert_eq!(ev.decision, exp_dec, "item={item_id}");
        assert_eq!(ev.tier.as_deref(), exp_tier, "item={item_id}");
        assert_eq!(ev.score, exp_score, "item={item_id}");
        assert_eq!(ev.expected_value, exp_ev, "item={item_id}");
        assert_eq!(ev.max_offer, exp_mo, "item={item_id}");

        if passes_threshold(&ev, "strong", 0) {
            let msg = compose(&full_l, &ev, "initial", std::slice::from_ref(&search.name), "");
            assert!(msg.title.contains("DEAL FOUND"));
            assert!(msg.body.contains("Score "));
        }
    }

    // Verify keyword_match helper
    assert!(keyword_match("ryzen", "HP EliteBook 845 G8 Ryzen 7 PRO 5850U"));
    assert!(keyword_match("(10850h, 10750h)", "Dell Latitude 5511 i7-10850H"));
    assert!(!keyword_match("(10850h, 10750h)", "HP EliteBook 845 G8 Ryzen 7"));
}
