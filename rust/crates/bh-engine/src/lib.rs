//! Async discovery engine, worker skeleton, and storage/source/notifier traits.

pub mod engine;
pub mod notifier;
pub mod postgres;
pub mod source;
pub mod store;
pub mod worker;

pub use engine::{Engine, EngineError, PollResult};
pub use notifier::{InMemoryNotifier, Notifier, NotifyError, NtfyNotifier, NtfyPayload};
pub use source::{EbayBrowseClient, EbayBrowseConfig, FixtureSource, Source, SourceError};
pub use store::{
    FeedItem, InMemoryStore, MatchState, NotificationRecord, PostgresStore, PostgresStoreConfig,
    Store, StoreError, Upserted,
};
pub use worker::Worker;
