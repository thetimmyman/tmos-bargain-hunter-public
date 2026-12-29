//! Hardware specification catalog: exact CPU SKUs and laptop model families.

use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;
use serde::{Deserialize, Deserializer, Serialize};

const DEFAULT_CPUS_YAML: &str = include_str!("../../../../src/bargain_hunter/catalog/cpus.yaml");
const DEFAULT_MODELS_YAML: &str = include_str!("../../../../src/bargain_hunter/catalog/models.yaml");

fn null_default<'de, D, T>(deserializer: D) -> Result<T, D::Error>
where
    T: Default + Deserialize<'de>,
    D: Deserializer<'de>,
{
    let opt = Option::deserialize(deserializer)?;
    Ok(opt.unwrap_or_default())
}

fn default_verification() -> String {
    "unverified".to_string()
}

fn null_verification<'de, D>(deserializer: D) -> Result<String, D::Error>
where
    D: Deserializer<'de>,
{
    let opt: Option<String> = Option::deserialize(deserializer)?;
    Ok(opt.unwrap_or_else(default_verification))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CpuSpec {
    pub sku: String,
    pub vendor: String,
    pub cores: u32,
    pub threads: u32,
    #[serde(default, deserialize_with = "null_default")]
    pub family: String,
    #[serde(default, deserialize_with = "null_default")]
    pub generation: String,
    #[serde(default, deserialize_with = "null_default")]
    pub architecture: String,
    #[serde(default)]
    pub launch_year: Option<u32>,
    #[serde(default)]
    pub p_cores: Option<u32>,
    #[serde(default)]
    pub e_cores: Option<u32>,
    #[serde(default)]
    pub base_ghz: Option<f64>,
    #[serde(default)]
    pub boost_ghz: Option<f64>,
    #[serde(default)]
    pub tdp_w: Option<f64>,
    #[serde(default, deserialize_with = "null_default")]
    pub memory_types: Vec<String>,
    #[serde(default)]
    pub max_memory_gb: Option<u32>,
    #[serde(default, deserialize_with = "null_default")]
    pub igpu: String,
    #[serde(default, deserialize_with = "null_default")]
    pub segment: String,
    #[serde(default, deserialize_with = "null_default")]
    pub aliases: Vec<String>,
    #[serde(default, deserialize_with = "null_default")]
    pub source_url: String,
    #[serde(default = "default_verification", deserialize_with = "null_verification")]
    pub verification: String,
    #[serde(default, deserialize_with = "null_default")]
    pub verified_on: String,
    #[serde(default, deserialize_with = "null_default")]
    pub note: String,
}

impl CpuSpec {
    pub fn verified(&self) -> bool {
        self.verification == "verified"
    }

    pub fn key(&self) -> String {
        cpu_key(&self.sku).unwrap_or_else(|| self.sku.to_lowercase())
    }

    pub fn is_pro(&self) -> bool {
        format!(" {} ", self.sku.to_lowercase()).contains(" pro ")
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelSpec {
    pub model: String,
    pub vendor: String,
    #[serde(default, deserialize_with = "null_default")]
    pub aliases: Vec<String>,
    #[serde(default, deserialize_with = "null_default")]
    pub cpu_options: Vec<String>,
    #[serde(default)]
    pub memory_slots: Option<u32>,
    #[serde(default, deserialize_with = "null_default")]
    pub soldered_memory_gb: Vec<u32>,
    #[serde(default, deserialize_with = "null_default")]
    pub memory_type: String,
    #[serde(default)]
    pub max_memory_gb: Option<u32>,
    #[serde(default, deserialize_with = "null_default")]
    pub storage: String,
    #[serde(default, deserialize_with = "null_default")]
    pub ethernet: String,
    #[serde(default, deserialize_with = "null_default")]
    pub charger: String,
    #[serde(default, deserialize_with = "null_default")]
    pub cooling_note: String,
    #[serde(default, deserialize_with = "null_default")]
    pub source_url: String,
    #[serde(default = "default_verification", deserialize_with = "null_verification")]
    pub verification: String,
    #[serde(default, deserialize_with = "null_default")]
    pub verified_on: String,
    #[serde(default, deserialize_with = "null_default")]
    pub note: String,
}

impl ModelSpec {
    pub fn verified(&self) -> bool {
        self.verification == "verified"
    }

    pub fn soldered_label(&self) -> String {
        if self.soldered_memory_gb.is_empty() {
            String::new()
        } else {
            let joined = self
                .soldered_memory_gb
                .iter()
                .map(u32::to_string)
                .collect::<Vec<_>>()
                .join("/");
            format!("{joined} GB soldered")
        }
    }

    pub fn cpu_vendor(&self) -> Option<&'static str> {
        let mut vendors = HashSet::new();
        for c in &self.cpu_options {
            if c.to_lowercase().contains("ryzen") {
                vendors.insert("AMD");
            } else {
                vendors.insert("Intel");
            }
        }
        if vendors.len() == 1 {
            vendors.into_iter().next()
        } else {
            None
        }
    }
}

fn amd_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(r"(?i)(?<![\w.])([2-9]\d{3})\s?(u|h|hs|hx)(?![a-z0-9])").unwrap()
    })
}

fn intel_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(r"(?i)(?<![\w.])i[3579]\s?-?\s?(\d{4,5}(?:u|h|hk|hx|p|g[147]|y)\d?)(?![a-z0-9])")
            .unwrap()
    })
}

fn intel_bare_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(r"(?i)(?<![\w.-])(1[0-4]\d{2,3}(?:u|h|hx|p|g[147]))(?![a-z0-9])").unwrap()
    })
}

fn pro_word_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\bpro\b").unwrap())
}

fn intel_token_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r" i[3579] ").unwrap())
}

fn non_alnum_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[^a-z0-9]+").unwrap())
}

pub fn norm(s: &str) -> String {
    non_alnum_re()
        .replace_all(&s.to_lowercase(), " ")
        .trim()
        .to_string()
}

pub fn cpu_key(text: &str) -> Option<String> {
    cpu_keys(text).into_iter().next()
}

/// All distinct CPU model keys mentioned in `text`, in order.
pub fn cpu_keys(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let t = text.replace('\u{2011}', "-");
    for cap in intel_re().captures_iter(&t).flatten() {
        if let Some(m) = cap.get(1) {
            out.push(m.as_str().to_lowercase());
        }
    }
    for cap in amd_re().captures_iter(&t).flatten() {
        if let (Some(num), Some(suf)) = (cap.get(1), cap.get(2)) {
            out.push(format!("{}{}", num.as_str(), suf.as_str()).to_lowercase());
        }
    }
    for cap in intel_bare_re().captures_iter(&t).flatten() {
        if let Some(m) = cap.get(1) {
            out.push(m.as_str().to_lowercase());
        }
    }
    let mut seen = Vec::new();
    for k in out {
        if !seen.contains(&k) {
            seen.push(k);
        }
    }
    seen
}

#[derive(Debug, Clone)]
pub struct Catalog {
    pub cpus: Vec<CpuSpec>,
    pub models: Vec<ModelSpec>,
    by_key: HashMap<String, Vec<usize>>,
    by_sku: HashMap<String, usize>,
    model_aliases: Vec<(String, usize)>,
}

impl Catalog {
    pub fn new(cpus: Vec<CpuSpec>, models: Vec<ModelSpec>) -> Self {
        let mut by_key: HashMap<String, Vec<usize>> = HashMap::new();
        let mut by_sku: HashMap<String, usize> = HashMap::new();
        for (i, c) in cpus.iter().enumerate() {
            by_key.entry(c.key()).or_default().push(i);
            by_sku.insert(c.sku.to_lowercase(), i);
        }
        let mut model_aliases: Vec<(String, usize)> = Vec::new();
        for (i, m) in models.iter().enumerate() {
            model_aliases.push((norm(&m.model), i));
            for a in &m.aliases {
                model_aliases.push((norm(a), i));
            }
        }
        // Stable sort by descending alias length so longer alias wins, preserving YAML order on ties.
        model_aliases.sort_by_key(|a| std::cmp::Reverse(a.0.len()));
        Self {
            cpus,
            models,
            by_key,
            by_sku,
            model_aliases,
        }
    }

    pub fn from_yaml(cpus_yaml: &str, models_yaml: &str) -> Result<Self, serde_yaml::Error> {
        let cpus: Vec<CpuSpec> = if cpus_yaml.trim().is_empty() {
            Vec::new()
        } else {
            serde_yaml::from_str(cpus_yaml)?
        };
        let models: Vec<ModelSpec> = if models_yaml.trim().is_empty() {
            Vec::new()
        } else {
            serde_yaml::from_str(models_yaml)?
        };
        Ok(Self::new(cpus, models))
    }

    pub fn default_catalog() -> &'static Self {
        static CAT: OnceLock<Catalog> = OnceLock::new();
        CAT.get_or_init(|| {
            Self::from_yaml(DEFAULT_CPUS_YAML, DEFAULT_MODELS_YAML)
                .expect("embedded catalog YAML must be valid")
        })
    }

    pub fn cpu(&self, sku: &str) -> Option<&CpuSpec> {
        self.by_sku.get(&sku.to_lowercase()).map(|&i| &self.cpus[i])
    }

    pub fn resolve_cpu(&self, key: &str, context: &str) -> Option<&CpuSpec> {
        let options = self.by_key.get(&key.to_lowercase())?;
        if options.is_empty() {
            return None;
        }
        if options.len() == 1 {
            return Some(&self.cpus[options[0]]);
        }
        let wants_pro = pro_word_re().is_match(context);
        for &idx in options {
            if self.cpus[idx].is_pro() == wants_pro {
                return Some(&self.cpus[idx]);
            }
        }
        Some(&self.cpus[options[0]])
    }

    pub fn match_model(&self, text: &str) -> Option<&ModelSpec> {
        let t = format!(" {} ", norm(text));
        let says_amd = t.contains(" amd ") || t.contains(" ryzen ");
        let says_intel = t.contains(" intel ") || intel_token_re().is_match(&t);
        for (alias, idx) in &self.model_aliases {
            let needle = format!(" {alias} ");
            if !t.contains(&needle) {
                continue;
            }
            let m = &self.models[*idx];
            let v = m.cpu_vendor();
            if v == Some("AMD") && says_intel && !says_amd {
                continue;
            }
            if v == Some("Intel") && says_amd && !says_intel {
                continue;
            }
            return Some(m);
        }
        None
    }

    pub fn qualifying_cpus(&self, min_cores: u32, vendor: Option<&str>) -> Vec<&CpuSpec> {
        let mut out: Vec<&CpuSpec> = self
            .cpus
            .iter()
            .filter(|c| c.cores >= min_cores && vendor.is_none_or(|v| c.vendor == v))
            .collect();
        out.sort_by(|a, b| b.cores.cmp(&a.cores).then_with(|| a.sku.cmp(&b.sku)));
        out
    }

    pub fn search(&self, q: &str) -> (Vec<&CpuSpec>, Vec<&ModelSpec>) {
        let n = norm(q);
        let cpus = self
            .cpus
            .iter()
            .filter(|c| {
                if n.is_empty() {
                    return true;
                }
                let mut parts = vec![
                    c.sku.as_str(),
                    c.family.as_str(),
                    c.generation.as_str(),
                    c.architecture.as_str(),
                ];
                parts.extend(c.aliases.iter().map(String::as_str));
                norm(&parts.join(" ")).contains(&n)
            })
            .collect();
        let models = self
            .models
            .iter()
            .filter(|m| {
                if n.is_empty() {
                    return true;
                }
                let mut parts = vec![m.model.as_str()];
                parts.extend(m.aliases.iter().map(String::as_str));
                parts.extend(m.cpu_options.iter().map(String::as_str));
                norm(&parts.join(" ")).contains(&n)
            })
            .collect();
        (cpus, models)
    }
}
