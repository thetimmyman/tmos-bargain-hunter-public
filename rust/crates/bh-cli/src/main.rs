//! CLI entrypoint for the Rust port of tmos-bargain-hunter.

use std::collections::HashMap;
use std::net::{IpAddr, SocketAddr};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use bh_core::filter::{Evaluator, generic_filter};
use bh_core::fixture::FixtureReader;
use bh_core::hardware::{HardwareEvaluator, default_rescue_search};
use bh_core::settings::AppSettings;
use bh_engine::{
    EbayBrowseClient, EbayBrowseConfig, FixtureSource, InMemoryNotifier, InMemoryStore, Notifier,
    NtfyNotifier, PostgresStore, PostgresStoreConfig, Source, Store, Worker,
};
use bh_web::{AppState, build_router};
use chrono::Utc;
use clap::{Parser, Subcommand};
use serde_json::json;

#[derive(Parser)]
#[command(name = "bargain-hunter", about = "Rust port of tmos-bargain-hunter")]
struct Cli {
    #[command(subcommand)]
    cmd: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Filter and evaluate every listing in a fixture JSON file and output JSON.
    EvalFixture {
        /// Path to fixture JSON (e.g. examples/demo-listings.json)
        path: PathBuf,
    },
    /// Apply PostgreSQL migrations (001..004) and optionally seed default searches.
    Migrate {
        /// PostgreSQL connection URL (falls back to BH_DATABASE_URL)
        #[arg(long)]
        database_url: Option<String>,
        /// Seed the default rescue search if saved_searches is empty
        #[arg(long, default_value_t = true)]
        seed_defaults: bool,
    },
    /// Run a single worker poll cycle (offline fixture or live Postgres/eBay/ntfy).
    WorkerOnce {
        /// Path to fixture JSON (overrides live eBay source)
        #[arg(long)]
        fixture: Option<PathBuf>,
        /// PostgreSQL connection URL (falls back to BH_DATABASE_URL; omitted => in-memory)
        #[arg(long)]
        database_url: Option<String>,
    },
    /// Run the continuous polling worker loop until SIGINT/SIGTERM.
    Worker {
        /// Path to fixture JSON (overrides live eBay source)
        #[arg(long)]
        fixture: Option<PathBuf>,
        /// PostgreSQL connection URL (falls back to BH_DATABASE_URL)
        #[arg(long)]
        database_url: Option<String>,
        /// Sleep interval between poll cycles in seconds
        #[arg(long, default_value_t = 60)]
        interval_secs: u64,
    },
    /// Check worker heartbeat freshness in PostgreSQL; exit 1 if stale or missing.
    Health {
        /// Heartbeat worker name
        #[arg(long, default_value = "poller")]
        name: String,
        /// Maximum acceptable heartbeat age in seconds
        #[arg(long, default_value_t = 300.0)]
        max_age: f64,
        /// PostgreSQL connection URL (falls back to BH_DATABASE_URL)
        #[arg(long)]
        database_url: Option<String>,
    },
    /// Micro-benchmark filter + hardware scoring on a fixture file.
    Bench {
        /// Path to fixture JSON
        path: PathBuf,
        /// Number of full-fixture iterations
        #[arg(long, default_value_t = 1000)]
        iters: usize,
    },
    /// Serve the web dashboard and /healthz endpoint.
    Serve {
        /// Optional fixture JSON to seed via one offline worker poll on startup
        #[arg(long)]
        fixture: Option<PathBuf>,
        /// Bind address
        #[arg(long, default_value = "127.0.0.1:8760")]
        bind: SocketAddr,
        /// PostgreSQL connection URL (falls back to BH_DATABASE_URL; omitted => in-memory)
        #[arg(long)]
        database_url: Option<String>,
    },
    /// Serve the web dashboard using --host/--port (compatible with Python CLI/Docker CMD).
    Web {
        /// Host IP to bind
        #[arg(long, default_value = "0.0.0.0")]
        host: IpAddr,
        /// Port to bind
        #[arg(long, default_value_t = 8760)]
        port: u16,
        /// Optional fixture JSON to seed via one offline worker poll on startup
        #[arg(long)]
        fixture: Option<PathBuf>,
        /// PostgreSQL connection URL (falls back to BH_DATABASE_URL; omitted => in-memory)
        #[arg(long)]
        database_url: Option<String>,
    },
}

fn resolve_database_url(cli_arg: Option<String>) -> Option<String> {
    cli_arg
        .filter(|s| !s.is_empty())
        .or_else(|| std::env::var("BH_DATABASE_URL").ok().filter(|s| !s.is_empty()))
}

async fn connect_pg(database_url: Option<String>) -> Result<PostgresStore, Box<dyn std::error::Error>> {
    let url = resolve_database_url(database_url)
        .ok_or("BH_DATABASE_URL is not set and --database-url was not provided")?;
    let max_connections = std::env::var("BH_DB_MAX_CONNECTIONS")
        .ok()
        .and_then(|s| s.parse::<u32>().ok())
        .unwrap_or(5);
    let store = PostgresStore::connect(PostgresStoreConfig {
        database_url: url,
        max_connections,
    })
    .await?;
    Ok(store)
}

async fn build_store(
    database_url: Option<String>,
    migrate_and_seed: bool,
) -> Result<Arc<dyn Store>, Box<dyn std::error::Error>> {
    if let Some(url) = resolve_database_url(database_url) {
        let pg = connect_pg(Some(url)).await?;
        if migrate_and_seed {
            pg.migrate().await?;
            if pg.list_searches().await?.is_empty() {
                pg.upsert_search(&default_rescue_search()).await?;
            }
        }
        Ok(Arc::new(pg))
    } else {
        Ok(Arc::new(InMemoryStore::new(
            AppSettings::default(),
            vec![default_rescue_search()],
        )))
    }
}

fn build_sources(fixture: Option<PathBuf>) -> Result<HashMap<String, Arc<dyn Source>>, Box<dyn std::error::Error>> {
    let mut sources: HashMap<String, Arc<dyn Source>> = HashMap::new();
    let fixture_path = fixture.or_else(|| {
        if std::env::var("BH_SOURCE").ok().as_deref() == Some("fixture") {
            std::env::var("BH_FIXTURE_PATH").ok().map(PathBuf::from)
        } else {
            None
        }
    });
    if let Some(path) = fixture_path {
        sources.insert("ebay".to_string(), Arc::new(FixtureSource::new(path)));
    } else {
        let cfg = EbayBrowseConfig::from_env();
        sources.insert("ebay".to_string(), Arc::new(EbayBrowseClient::new(cfg)));
    }
    Ok(sources)
}

fn build_notifier() -> Result<Arc<dyn Notifier>, Box<dyn std::error::Error>> {
    if let Ok(url) = std::env::var("BH_NTFY_URL")
        && !url.is_empty()
    {
        let mut ntfy = NtfyNotifier::from_url(&url)?;
        if let Ok(token) = std::env::var("BH_NTFY_TOKEN")
            && !token.is_empty()
        {
            ntfy = ntfy.with_token(token);
        }
        return Ok(Arc::new(ntfy));
    }
    Ok(Arc::new(InMemoryNotifier::new()))
}

async fn serve_http(
    bind: SocketAddr,
    fixture: Option<PathBuf>,
    database_url: Option<String>,
) -> Result<(), Box<dyn std::error::Error>> {
    let store = build_store(database_url, true).await?;
    if let Some(fixture_path) = fixture {
        let notifier = Arc::new(InMemoryNotifier::new());
        let mut sources: HashMap<String, Arc<dyn Source>> = HashMap::new();
        sources.insert(
            "ebay".to_string(),
            Arc::new(FixtureSource::new(fixture_path)),
        );
        let worker = Worker::new(store.clone(), sources, notifier);
        let _ = worker.poll_once().await?;
    }
    let api_token = std::env::var("BH_API_TOKEN").ok().filter(|s| !s.is_empty());
    let app = build_router(AppState::new(store, api_token));
    let listener = tokio::net::TcpListener::bind(bind).await?;
    tracing::info!("listening on http://{bind}");
    axum::serve(listener, app).await?;
    Ok(())
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .init();

    let cli = Cli::parse();
    match cli.cmd {
        Command::EvalFixture { path } => {
            let reader = FixtureReader::new(&path);
            let entries = reader.load_entries()?;
            let hw = HardwareEvaluator::new();
            let search = default_rescue_search();
            let settings = AppSettings::default();

            let mut results = Vec::new();
            for entry in &entries {
                let summary_listing = bh_core::fixture::entry_to_listing(entry, false);
                if let Some(reason) = generic_filter(&summary_listing, &search) {
                    results.push(json!({
                        "item_id": summary_listing.source_item_id,
                        "stage": "filtered",
                        "reject_reason": reason,
                    }));
                    continue;
                }
                if let Some(q) = hw.quick(&summary_listing, &search, &settings) {
                    results.push(json!({
                        "item_id": summary_listing.source_item_id,
                        "stage": "quick",
                        "evaluation": q,
                    }));
                    continue;
                }
                let full_listing = bh_core::fixture::entry_to_listing(entry, true);
                let ev = hw.evaluate(&full_listing, &search, &settings);
                results.push(json!({
                    "item_id": full_listing.source_item_id,
                    "stage": "full",
                    "evaluation": ev,
                }));
            }
            println!("{}", serde_json::to_string_pretty(&results)?);
        }
        Command::Migrate {
            database_url,
            seed_defaults,
        } => {
            let pg = connect_pg(database_url).await?;
            let applied = pg.migrate().await?;
            let mut seeded = false;
            if seed_defaults && pg.list_searches().await?.is_empty() {
                pg.upsert_search(&default_rescue_search()).await?;
                seeded = true;
            }
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "applied_migrations": applied,
                    "seeded_default_search": seeded,
                }))?
            );
        }
        Command::WorkerOnce {
            fixture,
            database_url,
        } => {
            let store = build_store(database_url, true).await?;
            let sources = build_sources(fixture)?;
            let notifier = build_notifier()?;
            let worker = Worker::new(store, sources, notifier);
            let polled = worker.poll_once().await?;
            println!("{}", serde_json::to_string_pretty(&polled)?);
        }
        Command::Worker {
            fixture,
            database_url,
            interval_secs,
        } => {
            let store = build_store(database_url, true).await?;
            let sources = build_sources(fixture)?;
            let notifier = build_notifier()?;
            let worker = Worker::new(store, sources, notifier);
            let sleep_dur = Duration::from_secs(interval_secs.max(5));
            tracing::info!(interval_secs = sleep_dur.as_secs(), "starting worker loop");
            loop {
                match worker.poll_once().await {
                    Ok(res) => {
                        tracing::info!(searches = res.len(), "poll cycle complete");
                    }
                    Err(e) => {
                        tracing::error!(error = %e, "poll cycle failed");
                    }
                }
                tokio::select! {
                    _ = tokio::time::sleep(sleep_dur) => {}
                    _ = tokio::signal::ctrl_c() => {
                        tracing::info!("received shutdown signal, exiting worker");
                        break;
                    }
                }
            }
        }
        Command::Health {
            name,
            max_age,
            database_url,
        } => {
            let pg = connect_pg(database_url).await?;
            let hb = pg.last_heartbeat(&name).await?;
            match hb {
                None => {
                    eprintln!("{name} heartbeat missing");
                    std::process::exit(1);
                }
                Some(at) => {
                    let age = (Utc::now() - at).num_milliseconds() as f64 / 1000.0;
                    if age > max_age {
                        eprintln!("{name} heartbeat {age:.0}s old (max {max_age:.0}s)");
                        std::process::exit(1);
                    }
                    println!("{name} ok ({age:.0}s)");
                }
            }
        }
        Command::Bench { path, iters } => {
            let reader = FixtureReader::new(&path);
            let entries = reader.load_entries()?;
            let listings_summary: Vec<_> = entries
                .iter()
                .map(|e| bh_core::fixture::entry_to_listing(e, false))
                .collect();
            let listings_full: Vec<_> = entries
                .iter()
                .map(|e| bh_core::fixture::entry_to_listing(e, true))
                .collect();

            let hw = HardwareEvaluator::new();
            // Warm up catalog and compiled regexes.
            let _ = hw.catalog();
            let search = default_rescue_search();
            let settings = AppSettings::default();

            let start = Instant::now();
            let mut total_score_acc: i64 = 0;
            for _ in 0..iters {
                for (sum_l, full_l) in listings_summary.iter().zip(listings_full.iter()) {
                    if generic_filter(sum_l, &search).is_some() {
                        continue;
                    }
                    if hw.quick(sum_l, &search, &settings).is_some() {
                        continue;
                    }
                    let ev = hw.evaluate(full_l, &search, &settings);
                    total_score_acc += ev.score.unwrap_or(0);
                }
            }
            let elapsed = start.elapsed();
            let total_items = iters * entries.len();
            let us_per_batch = elapsed.as_secs_f64() * 1e6 / iters as f64;
            let us_per_item = elapsed.as_secs_f64() * 1e6 / total_items as f64;
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "iters": iters,
                    "items_per_iter": entries.len(),
                    "total_items": total_items,
                    "elapsed_ms": elapsed.as_secs_f64() * 1e3,
                    "us_per_batch": us_per_batch,
                    "us_per_item": us_per_item,
                    "checksum": total_score_acc,
                }))?
            );
        }
        Command::Serve {
            fixture,
            bind,
            database_url,
        } => {
            serve_http(bind, fixture, database_url).await?;
        }
        Command::Web {
            host,
            port,
            fixture,
            database_url,
        } => {
            let bind = SocketAddr::new(host, port);
            serve_http(bind, fixture, database_url).await?;
        }
    }

    Ok(())
}
