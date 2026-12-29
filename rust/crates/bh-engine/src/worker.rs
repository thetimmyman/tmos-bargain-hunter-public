//! Worker skeleton coordinating search polls, budget checks, and heartbeats.

use std::collections::HashMap;
use std::sync::Arc;

use crate::engine::{Engine, EngineError, PollResult};
use crate::notifier::Notifier;
use crate::source::Source;
use crate::store::Store;

pub struct Worker {
    store: Arc<dyn Store>,
    engine: Engine,
}

impl Worker {
    pub fn new(
        store: Arc<dyn Store>,
        sources: HashMap<String, Arc<dyn Source>>,
        notifier: Arc<dyn Notifier>,
    ) -> Self {
        let engine = Engine::new(Arc::clone(&store), sources, notifier);
        Self { store, engine }
    }

    /// Run one poll cycle across all configured searches and record a heartbeat.
    pub async fn poll_once(&self) -> Result<Vec<(i64, PollResult)>, EngineError> {
        let settings = self.store.load_settings().await?;
        let searches = self.store.list_searches().await?;
        let budget = settings.polling.daily_budget;
        let max_detail = settings.polling.detail_fetch_per_poll as usize;

        let mut results = Vec::new();
        for search in &searches {
            let used = self.store.calls_today(&search.source).await?;
            if used >= budget {
                continue;
            }
            let remaining = (budget - used).saturating_sub(1) as usize;
            let detail_budget = max_detail.min(remaining);
            let res = self.engine.poll(search, &settings, detail_budget).await?;
            results.push((search.id, res));
        }
        self.store.heartbeat("poller").await?;
        Ok(results)
    }
}
