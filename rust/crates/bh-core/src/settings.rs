//! Runtime settings with defaults and deep-merge support.

use indexmap::IndexMap;
use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
#[derive(Default)]
pub struct AppSettings {
    pub polling: PollingSettings,
    pub scoring: ScoringSettings,
    pub hardware: HardwareSettings,
    pub tax: TaxSettings,
    pub llm: LlmSettings,
    pub notify: NotifySettings,
    pub retention: RetentionSettings,
    pub privacy: PrivacySettings,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct PollingSettings {
    pub daily_budget: u32,
    pub detail_fetch_per_poll: u32,
    pub detail_reserve_pct: f64,
    pub backoff_max_s: u64,
    pub adaptive: bool,
    pub watchlist_refresh_minutes: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ScoringSettings {
    pub weights: IndexMap<String, f64>,
    pub tiers: TierThresholds,
    pub exceptional_max_price_ratio: f64,
    pub auction_max_tier: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TierThresholds {
    pub exceptional: i64,
    pub strong: i64,
    pub review: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct HardwareSettings {
    pub valuation: HardwareValuation,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct HardwareValuation {
    pub base_value: f64,
    pub per_core: f64,
    pub smt_bonus: f64,
    pub arch_multiplier: IndexMap<String, f64>,
    pub extra_costs: IndexMap<String, f64>,
    pub success_probability: IndexMap<String, f64>,
    pub defect_penalty: IndexMap<String, f64>,
    pub min_margin_pct: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TaxSettings {
    pub estimate: bool,
    pub rate_pct: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LlmSettings {
    pub enabled: bool,
    pub base_url: String,
    pub model: String,
    pub vision_model: String,
    pub timeout_s: u64,
    pub transport: String,
    pub thinking: bool,
    pub max_per_hour: u32,
    pub min_tier: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct NotifySettings {
    pub dashboard: bool,
    pub update_on_analysis: bool,
    pub max_update_per_listing: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct RetentionSettings {
    pub ended_listing_days: u32,
    pub rejected_listing_days: u32,
    pub raw_json_hours: u32,
    pub poll_runs_days: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
#[serde(default)]
pub struct PrivacySettings {
    pub store_seller_ids: bool,
}


impl Default for PollingSettings {
    fn default() -> Self {
        Self {
            daily_budget: 4500,
            detail_fetch_per_poll: 6,
            detail_reserve_pct: 25.0,
            backoff_max_s: 3600,
            adaptive: true,
            watchlist_refresh_minutes: 360,
        }
    }
}

impl Default for ScoringSettings {
    fn default() -> Self {
        let mut weights = IndexMap::new();
        weights.insert("value".into(), 0.35);
        weights.insert("compute".into(), 0.20);
        weights.insert("repair_risk".into(), 0.20);
        weights.insert("cluster".into(), 0.15);
        weights.insert("confidence".into(), 0.10);
        Self {
            weights,
            tiers: TierThresholds::default(),
            exceptional_max_price_ratio: 0.65,
            auction_max_tier: Some("strong".into()),
        }
    }
}

impl Default for TierThresholds {
    fn default() -> Self {
        Self {
            exceptional: 80,
            strong: 62,
            review: 40,
        }
    }
}

impl Default for HardwareValuation {
    fn default() -> Self {
        let mut arch_multiplier = IndexMap::new();
        for (k, v) in [
            ("Zen", 0.7),
            ("Zen+", 0.8),
            ("Zen 2", 1.0),
            ("Zen 3", 1.2),
            ("Zen 3+", 1.3),
            ("Zen 4", 1.45),
            ("Coffee Lake", 0.8),
            ("Comet Lake", 0.85),
            ("Tiger Lake", 0.95),
            ("Alder Lake", 1.0),
            ("Raptor Lake", 1.1),
        ] {
            arch_multiplier.insert(k.into(), v);
        }

        let mut extra_costs = IndexMap::new();
        for (k, v) in [
            ("missing_charger", 15.0),
            ("missing_ssd", 20.0),
            ("missing_cooling", 25.0),
            ("missing_ram", 0.0),
            ("battery_issue", 0.0),
            ("broken_screen", 0.0),
        ] {
            extra_costs.insert(k.into(), v);
        }

        let mut success_probability = IndexMap::new();
        success_probability.insert("claimed_working".into(), 0.9);
        success_probability.insert("unknown".into(), 0.65);
        success_probability.insert("claimed_broken".into(), 0.15);

        let mut defect_penalty = IndexMap::new();
        defect_penalty.insert("chassis_damage".into(), 0.03);
        defect_penalty.insert("damaged_hinge".into(), 0.02);
        defect_penalty.insert("missing_cooling".into(), 0.05);
        defect_penalty.insert("cosmetic".into(), 0.0);

        Self {
            base_value: 20.0,
            per_core: 11.0,
            smt_bonus: 6.0,
            arch_multiplier,
            extra_costs,
            success_probability,
            defect_penalty,
            min_margin_pct: 15.0,
        }
    }
}

impl Default for TaxSettings {
    fn default() -> Self {
        Self {
            estimate: false,
            rate_pct: 0.0,
        }
    }
}

impl Default for LlmSettings {
    fn default() -> Self {
        Self {
            enabled: false,
            base_url: "http://host.docker.internal:11434/v1".into(),
            model: "qwen3.8:27b".into(),
            vision_model: String::new(),
            timeout_s: 180,
            transport: "ollama".into(),
            thinking: false,
            max_per_hour: 30,
            min_tier: "review".into(),
        }
    }
}

impl Default for NotifySettings {
    fn default() -> Self {
        Self {
            dashboard: true,
            update_on_analysis: true,
            max_update_per_listing: 2,
        }
    }
}

impl Default for RetentionSettings {
    fn default() -> Self {
        Self {
            ended_listing_days: 3,
            rejected_listing_days: 7,
            raw_json_hours: 24,
            poll_runs_days: 30,
        }
    }
}

/// Deep-merge JSON override object over a base JSON value.
pub fn deep_merge(base: &Value, over: &Value) -> Value {
    match (base, over) {
        (Value::Object(b), Value::Object(o)) => {
            let mut out = b.clone();
            for (k, v) in o {
                if let Some(existing) = out.get(k)
                    && existing.is_object() && v.is_object() {
                        out.insert(k.clone(), deep_merge(existing, v));
                        continue;
                    }
                out.insert(k.clone(), v.clone());
            }
            Value::Object(out)
        }
        (_, o) => o.clone(),
    }
}

impl AppSettings {
    pub fn with_overrides(overrides: &Value) -> Result<Self, serde_json::Error> {
        let base = serde_json::to_value(Self::default())?;
        let merged = deep_merge(&base, overrides);
        serde_json::from_value(merged)
    }
}
