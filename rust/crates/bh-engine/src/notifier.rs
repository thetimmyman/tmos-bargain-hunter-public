//! Notification delivery trait, offline InMemoryNotifier, and live ntfy JSON publisher.

use std::sync::RwLock;
use std::time::Duration;

use async_trait::async_trait;
use bh_core::notify::{AlertMessage, ntfy_priority, ntfy_tags};
use serde::{Deserialize, Serialize};
use thiserror::Error;

#[derive(Debug, Error)]
pub enum NotifyError {
    #[error("notification delivery failed: {0}")]
    Delivery(String),
}

#[async_trait]
pub trait Notifier: Send + Sync {
    async fn deliver(&self, notification_id: i64, msg: &AlertMessage) -> Result<(), NotifyError>;
}

/// In-memory notifier for offline tests and dry runs.
#[derive(Default)]
pub struct InMemoryNotifier {
    sent: RwLock<Vec<(i64, AlertMessage)>>,
}

impl InMemoryNotifier {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn sent(&self) -> Vec<(i64, AlertMessage)> {
        self.sent.read().unwrap().clone()
    }
}

#[async_trait]
impl Notifier for InMemoryNotifier {
    async fn deliver(&self, notification_id: i64, msg: &AlertMessage) -> Result<(), NotifyError> {
        self.sent.write().unwrap().push((notification_id, msg.clone()));
        Ok(())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct NtfyAction {
    pub action: String,
    pub label: String,
    pub url: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct NtfyPayload {
    pub topic: String,
    pub title: String,
    pub message: String,
    pub priority: u8,
    pub tags: Vec<String>,
    pub click: String,
    pub actions: Vec<NtfyAction>,
}

/// Live native ntfy JSON publisher backed by `reqwest` (rustls).
#[derive(Debug, Clone)]
pub struct NtfyNotifier {
    pub endpoint: String,
    pub topic: String,
    http: reqwest::Client,
    bearer_token: Option<String>,
}

impl NtfyNotifier {
    pub fn new(endpoint: impl Into<String>, topic: impl Into<String>) -> Self {
        let http = reqwest::Client::builder()
            .connect_timeout(Duration::from_secs(5))
            .timeout(Duration::from_secs(10))
            .build()
            .expect("reqwest client builder should succeed");
        Self {
            endpoint: endpoint.into().trim_end_matches('/').to_string(),
            topic: topic.into(),
            http,
            bearer_token: None,
        }
    }

    /// Parse a channel URL such as `ntfy+https://ntfy.example/deals` or `http://127.0.0.1:8080/deals`.
    pub fn from_url(url: &str) -> Result<Self, NotifyError> {
        let stripped = url.strip_prefix("ntfy+").unwrap_or(url);
        let parsed = reqwest::Url::parse(stripped)
            .map_err(|e| NotifyError::Delivery(format!("invalid ntfy URL: {e}")))?;
        let host = parsed
            .host_str()
            .ok_or_else(|| NotifyError::Delivery("ntfy URL missing host".to_string()))?;
        let topic = parsed.path().trim_matches('/');
        if topic.is_empty() {
            return Err(NotifyError::Delivery(
                "ntfy URL missing topic path".to_string(),
            ));
        }
        let mut endpoint = format!("{}://{}", parsed.scheme(), host);
        if let Some(port) = parsed.port() {
            endpoint.push_str(&format!(":{port}"));
        }
        Ok(Self::new(endpoint, topic))
    }

    pub fn with_token(mut self, token: impl Into<String>) -> Self {
        let t = token.into();
        if !t.is_empty() {
            self.bearer_token = Some(t);
        }
        self
    }

    pub fn build_payload(&self, msg: &AlertMessage) -> NtfyPayload {
        NtfyPayload {
            topic: self.topic.clone(),
            title: msg.title.clone(),
            message: msg.body.clone(),
            priority: ntfy_priority(msg.tier.as_deref()),
            tags: ntfy_tags(msg.tier.as_deref())
                .into_iter()
                .map(ToString::to_string)
                .collect(),
            click: msg.url.clone(),
            actions: vec![NtfyAction {
                action: "view".to_string(),
                label: "Open listing".to_string(),
                url: msg.url.clone(),
            }],
        }
    }
}

#[async_trait]
impl Notifier for NtfyNotifier {
    async fn deliver(&self, _notification_id: i64, msg: &AlertMessage) -> Result<(), NotifyError> {
        let payload = self.build_payload(msg);
        let url = format!("{}/", self.endpoint.trim_end_matches('/'));
        let mut req = self.http.post(&url).json(&payload);
        if let Some(ref token) = self.bearer_token {
            req = req.bearer_auth(token);
        }
        let resp = req
            .send()
            .await
            .map_err(|e| NotifyError::Delivery(format!("ntfy request failed: {e}")))?;
        let status = resp.status();
        if !status.is_success() {
            let body = resp.text().await.unwrap_or_default();
            let snippet: String = body.chars().take(200).collect();
            return Err(NotifyError::Delivery(format!(
                "ntfy returned {}: {}",
                status.as_u16(),
                snippet
            )));
        }
        Ok(())
    }
}
