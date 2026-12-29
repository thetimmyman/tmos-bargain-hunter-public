//! Laptop / motherboard rescue evaluator.
//!
//! Identifies the exact CPU SKU and model family, checks hard requirements
//! (cores, RAM ceiling, slots, excluded defects), then scores with explicit
//! provenance on every finding.

use std::collections::HashSet;
use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;
use rust_decimal::Decimal;
use rust_decimal::prelude::ToPrimitive;
use serde_json::{Map, Value, json};

use crate::catalog::{Catalog, CpuSpec, ModelSpec, cpu_keys};
use crate::damage;
use crate::filter::{Evaluator, SearchSpec};
use crate::models::{Decision, Evaluation, Finding, Listing};
use crate::scoring::{clamp, combine, format_g, round_dp, round_i64, value_score};
use crate::settings::AppSettings;

pub const PRIORITY_MODELS: [&str; 10] = [
    "HP EliteBook 845 G7",
    "HP EliteBook 845 G8",
    "HP EliteBook 845 G9",
    "HP ProBook 445 G7",
    "HP ProBook 445 G8",
    "HP ProBook 445 G9",
    "Lenovo ThinkPad L14 Gen 1 AMD",
    "Lenovo ThinkPad L14 Gen 2 AMD",
    "Lenovo ThinkPad L14 Gen 3 AMD",
    "Lenovo ThinkPad L14 Gen 4 AMD",
];

fn board_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b(mother ?board|main ?board|system ?board|logic ?board|mainboard)\b")
            .unwrap()
    })
}

fn family_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b(ryzen\s*[3579](?:\s*pro)?|r[3579](?:\s*pro)?|core\s*i[3579]|i[3579])\b")
            .unwrap()
    })
}

fn digit_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"[3579]").unwrap())
}

fn ram_aspect_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)(\d{1,3})\s*GB").unwrap())
}

fn ram_title_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\b(\d{1,3})\s?GB\s*(?:DDR\d\w*\s*)?(?:RAM|memory|DDR\d)").unwrap())
}

fn soldered_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b(LPDDR\d\w*|soldered|on-?board (?:ram|memory)|(?:ram|memory) on-?board|integrated (?:ram|memory))\b")
            .unwrap()
    })
}

fn board_gb_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(
            r"(?i)(?<![\w.])(4|8|12|16|24|32|64)\s?GB\b(?!\s*(?:ssd|emmc|hdd|nvme|storage|rom|flash))",
        )
        .unwrap()
    })
}

fn gpu_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)(?:rtx|gtx|mx)\s?\d{3,4}|\b(?:nvidia|geforce|quadro|radeon|gpu|vram|gddr\d|graphics)\b|\b\d{4}\s?ti\b|\brx\s?\d{3,4}m?\b|\bt\d{3,4}\b|\ba\d{4}\b")
            .unwrap()
    })
}

fn fitted_re() -> &'static FancyRegex {
    static RE: OnceLock<FancyRegex> = OnceLock::new();
    RE.get_or_init(|| {
        FancyRegex::new(r"(?i)\b(with|w/|incl\w*|plus|so-?dimm|ddr\d\w*)(?![\w])|\+").unwrap()
    })
}

fn charger_mention_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)charger|adapter").unwrap())
}

const PROCESSOR_ASPECTS: [&str; 4] = ["Processor", "Processor Model", "CPU", "Processor Type"];
const RAM_ASPECTS: [&str; 4] = ["RAM Size", "RAM", "Memory", "Memory Size"];
const MEMORY_TYPE_ASPECTS: [&str; 3] = ["Memory Type", "RAM Type", "Type of Memory"];
const MODEL_ASPECTS: [&str; 2] = ["Model", "Product Line"];

fn aspect(listing: &Listing, names: &[&str]) -> String {
    for n in names {
        let n_lc = n.to_lowercase();
        for (k, v) in &listing.aspects {
            if k.to_lowercase() == n_lc && !v.is_empty() {
                return v.join(" ");
            }
        }
    }
    String::new()
}

/// Installed RAM as the seller states it: (GB, where it was stated).
pub fn installed_ram_gb(listing: &Listing) -> Option<(u32, &'static str)> {
    let asp = aspect(listing, &RAM_ASPECTS);
    if let Some(cap) = ram_aspect_re().captures(&asp)
        && let Ok(gb) = cap[1].parse::<u32>() {
            return Some((gb, "item specifics"));
        }
    if let Some(cap) = ram_title_re().captures(&listing.title)
        && let Ok(gb) = cap[1].parse::<u32>() {
            return Some((gb, "title"));
        }
    None
}

/// Why the listing's memory looks soldered, or None. Inferred: a catalog slot count wins.
pub fn soldered_hint(title: &str, extra: &str) -> Option<String> {
    let combined = format!("{title} {extra}");
    if let Some(cap) = soldered_re().captures(&combined) {
        return Some(format!("listing says {}", &cap[1]));
    }
    if board_re().is_match(title)
        && !gpu_re().is_match(title)
        && !fitted_re().is_match(title).unwrap_or(false)
        && let Ok(Some(cap)) = board_gb_re().captures(title)
            && let Some(m) = cap.get(1) {
                return Some(format!("board listed with {} GB on it", m.as_str()));
            }
    None
}

#[derive(Debug, Clone)]
pub struct CpuResolution<'a> {
    pub cpu: Option<&'a CpuSpec>,
    pub sku_source: &'static str, // title | aspect | description | inferred | none
    pub candidates: Vec<&'a CpuSpec>,
    pub unknown_keys: Vec<String>,
    pub conflict: Option<String>,
}

pub fn resolve_cpu<'a>(
    listing: &Listing,
    catalog: &'a Catalog,
    model: Option<&ModelSpec>,
) -> CpuResolution<'a> {
    let title = listing.title.as_str();
    let asp = aspect(listing, &PROCESSOR_ASPECTS);
    let title_keys = cpu_keys(title);
    let aspect_keys = cpu_keys(&asp);

    let mut conflict = None;
    if !title_keys.is_empty() && !aspect_keys.is_empty() {
        let tset: HashSet<&str> = title_keys.iter().map(String::as_str).collect();
        if !aspect_keys.iter().any(|k| tset.contains(k.as_str())) {
            conflict = Some(format!(
                "title says {} but item specifics say {}",
                title_keys.join(", "),
                aspect_keys.join(", ")
            ));
        }
    }
    if title_keys.len() > 1 {
        conflict = Some(format!("title names several CPUs ({})", title_keys.join(", ")));
    }

    for (src, text, keys) in [
        ("title", title, &title_keys),
        ("aspect", asp.as_str(), &aspect_keys),
    ] {
        if keys.is_empty() {
            continue;
        }
        let mut found = Vec::new();
        let mut unknown = Vec::new();
        for k in keys {
            if let Some(c) = catalog.resolve_cpu(k, text) {
                found.push(c);
            } else {
                unknown.push(k.clone());
            }
        }
        if keys.len() == 1 {
            return CpuResolution {
                cpu: found.first().copied(),
                sku_source: src,
                candidates: found,
                unknown_keys: unknown,
                conflict,
            };
        }
        return CpuResolution {
            cpu: None,
            sku_source: src,
            candidates: found,
            unknown_keys: unknown,
            conflict,
        };
    }

    let desc = listing.description.as_deref().unwrap_or("");
    let desc_keys = cpu_keys(desc);
    if desc_keys.len() == 1
        && let Some(c) = catalog.resolve_cpu(&desc_keys[0], desc) {
            return CpuResolution {
                cpu: Some(c),
                sku_source: "description",
                candidates: vec![c],
                unknown_keys: Vec::new(),
                conflict,
            };
        }

    // No SKU anywhere: narrow by marketing family within the model's options.
    if let Some(m) = model
        && !m.cpu_options.is_empty() {
            let mut options: Vec<&CpuSpec> = m
                .cpu_options
                .iter()
                .filter_map(|s| catalog.cpu(s))
                .collect();
            let combined = format!("{title} {asp}");
            if let Some(fam) = family_re().captures(&combined) {
                let fam_str = &fam[1];
                if let Some(dm) = digit_re().find(fam_str) {
                    let digit = dm.as_str();
                    let wants_pro = fam_str.to_lowercase().contains("pro");
                    let pat = Regex::new(&format!(
                        r"\b(ryzen|i){digit}\b|ryzen {digit}|i{digit}-"
                    ))
                    .unwrap();
                    let any_pro = options.iter().any(|o| o.is_pro());
                    options.retain(|c| {
                            pat.is_match(&c.sku.to_lowercase())
                                && (c.is_pro() == wants_pro || !any_pro)
                        });
                }
            }
            if options.len() == 1 {
                return CpuResolution {
                    cpu: Some(options[0]),
                    sku_source: "inferred",
                    candidates: options,
                    unknown_keys: Vec::new(),
                    conflict,
                };
            }
            return CpuResolution {
                cpu: None,
                sku_source: "none",
                candidates: options,
                unknown_keys: Vec::new(),
                conflict,
            };
        }

    CpuResolution {
        cpu: None,
        sku_source: "none",
        candidates: Vec::new(),
        unknown_keys: desc_keys,
        conflict,
    }
}

#[derive(Debug, Clone)]
pub struct HardwareEvaluator {
    catalog: Option<Catalog>,
}

impl Default for HardwareEvaluator {
    fn default() -> Self {
        Self::new()
    }
}

impl HardwareEvaluator {
    pub fn new() -> Self {
        Self { catalog: None }
    }

    pub fn with_catalog(catalog: Catalog) -> Self {
        Self {
            catalog: Some(catalog),
        }
    }

    pub fn catalog(&self) -> &Catalog {
        self.catalog
            .as_ref()
            .unwrap_or_else(|| Catalog::default_catalog())
    }

    fn merged_req(&self, search: &SearchSpec) -> Map<String, Value> {
        let mut req = self.default_requirements();
        for (k, v) in &search.requirements {
            req.insert(k.clone(), v.clone());
        }
        req
    }
}

fn req_u32(req: &Map<String, Value>, key: &str, default: u32) -> u32 {
    req.get(key)
        .and_then(Value::as_u64)
        .map(|v| v as u32)
        .unwrap_or(default)
}

fn req_bool(req: &Map<String, Value>, key: &str, default: bool) -> bool {
    req.get(key).and_then(Value::as_bool).unwrap_or(default)
}

fn req_str<'a>(req: &'a Map<String, Value>, key: &str, default: &'a str) -> &'a str {
    req.get(key).and_then(Value::as_str).unwrap_or(default)
}

fn req_str_vec(req: &Map<String, Value>, key: &str) -> Vec<String> {
    req.get(key)
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_default()
}

impl Evaluator for HardwareEvaluator {
    fn name(&self) -> &'static str {
        "hardware"
    }

    fn label(&self) -> &'static str {
        "Laptop / motherboard rescue"
    }

    fn default_requirements(&self) -> Map<String, Value> {
        let mut m = Map::new();
        m.insert("min_cores".into(), json!(6));
        m.insert("preferred_cores".into(), json!(8));
        m.insert("cpu_vendors".into(), json!([]));
        m.insert("min_max_ram_gb".into(), json!(32));
        m.insert("preferred_max_ram_gb".into(), json!(64));
        m.insert("min_ram_slots".into(), json!(0));
        m.insert("preferred_ram_slots".into(), json!(2));
        m.insert("ssd".into(), json!("preferred"));
        m.insert("charger".into(), json!("preferred"));
        m.insert("cooling".into(), json!("strongly_preferred"));
        m.insert("accepted_defects".into(), json!(damage::default_accepted()));
        m.insert("excluded_defects".into(), json!(damage::default_excluded()));
        m.insert("unknown_condition".into(), json!("review"));
        m.insert("unknown_cpu".into(), json!("review"));
        m.insert("allow_bare_board".into(), json!(true));
        m.insert("priority_models".into(), json!([]));
        m.insert("best_offer_headroom_pct".into(), json!(20));
        m
    }

    fn quick(
        &self,
        listing: &Listing,
        search: &SearchSpec,
        _settings: &AppSettings,
    ) -> Option<Evaluation> {
        let req = self.merged_req(search);
        let ev = damage::scan(&listing.title, &listing.title);
        if let Some(ref part) = ev.part_only
            && !board_re().is_match(&listing.title) {
                return Some(Evaluation::reject(format!("part, not a machine ('{part}')")));
            }
        if board_re().is_match(&listing.title) && !req_bool(&req, "allow_bare_board", true) {
            return Some(Evaluation::reject("bare motherboard not wanted"));
        }
        let excluded_defects = req_str_vec(&req, "excluded_defects");
        if let Some(first_ex) = ev
            .defects
            .keys()
            .find(|k| excluded_defects.iter().any(|e| e == *k))
        {
            return Some(Evaluation::reject(format!(
                "title reports {}",
                damage::label(first_ex).to_lowercase()
            )));
        }
        let cat = self.catalog();
        let model = cat.match_model(&listing.title);
        let min_ram_slots = req_u32(&req, "min_ram_slots", 0);
        if min_ram_slots > 0 && model.and_then(|m| m.memory_slots).is_none()
            && let Some(hint) = soldered_hint(&listing.title, "") {
                return Some(Evaluation::reject(format!(
                    "memory looks soldered ({hint}); {min_ram_slots} SO-DIMM slots required"
                )));
            }
        let res = resolve_cpu(listing, cat, model);
        let min_cores = req_u32(&req, "min_cores", 6);
        if let Some(cpu) = res.cpu
            && cpu.verified() && res.sku_source != "inferred" && cpu.cores < min_cores {
                return Some(Evaluation::reject(format!(
                    "{} has {} cores (verified), below {}",
                    cpu.sku, cpu.cores, min_cores
                )));
            }
        if !res.candidates.is_empty()
            && res.cpu.is_none()
            && res
                .candidates
                .iter()
                .all(|c| c.verified() && c.cores < min_cores)
        {
            return Some(Evaluation::reject(format!(
                "every CPU named has fewer than {min_cores} cores"
            )));
        }
        let vendors = req_str_vec(&req, "cpu_vendors");
        if let Some(cpu) = res.cpu
            && !vendors.is_empty() && !vendors.iter().any(|v| v == &cpu.vendor) {
                return Some(Evaluation::reject(format!("{} CPU not wanted", cpu.vendor)));
            }
        None
    }

    fn wants_details(&self, listing: &Listing, _search: &SearchSpec) -> bool {
        !listing.details_fetched
    }

    fn evaluate(
        &self,
        listing: &Listing,
        search: &SearchSpec,
        settings: &AppSettings,
    ) -> Evaluation {
        let req = self.merged_req(search);
        let val = &settings.hardware.valuation;
        let cat = self.catalog();

        if let Some(quick_ev) = self.quick(listing, search, settings) {
            return combine(quick_ev, settings, None, false);
        }

        let text_parts: Vec<&str> = [
            Some(listing.title.as_str()),
            listing.condition.as_deref(),
            listing.condition_description.as_deref(),
            listing.description.as_deref(),
        ]
        .into_iter()
        .flatten()
        .filter(|s| !s.is_empty())
        .collect();
        let text = text_parts.join("\n");

        let model = cat.match_model(&listing.title).or_else(|| {
            let extra = format!("{} {}", aspect(listing, &MODEL_ASPECTS), listing.title);
            cat.match_model(&extra)
        });
        let res = resolve_cpu(listing, cat, model);
        let evidence = damage::scan(&text, &listing.title);
        let is_board = board_re().is_match(&listing.title);
        let ram = installed_ram_gb(listing);
        let soldered_only = model.is_some_and(|m| m.memory_slots == Some(0));
        let ceiling = if soldered_only {
            ram.map(|(gb, _)| gb)
        } else {
            model.and_then(|m| m.max_memory_gb)
        };

        let mut out = Evaluation::new(Decision::Match);
        let delivered = listing.delivered_price().and_then(|d| d.to_f64());

        // --- identification ---
        let cpu = res.cpu;
        if let Some(c) = cpu {
            let prov = if res.sku_source == "inferred" {
                "inferred"
            } else {
                "seller"
            };
            let src_detail = match res.sku_source {
                "title" => "named in title",
                "aspect" => "item specifics",
                "description" => "description",
                "inferred" => "inferred from model + family; not stated by seller",
                _ => "",
            };
            out.findings
                .push(Finding::new("cpu_sku", "CPU", c.sku.as_str(), prov, src_detail));
            let spec_prov = if c.verified() && prov != "inferred" {
                "verified"
            } else {
                "inferred"
            };
            let cores_detail = if c.verified() {
                c.source_url.as_str()
            } else if !c.note.is_empty() {
                c.note.as_str()
            } else {
                "catalog entry not yet verified"
            };
            out.findings.push(Finding::new(
                "cpu_cores",
                "Physical cores / threads",
                format!("{}C/{}T", c.cores, c.threads),
                spec_prov,
                cores_detail,
            ));
            if !c.architecture.is_empty() {
                let arch_val = format!("{} · {}", c.generation, c.architecture);
                let arch_trimmed = arch_val.trim_matches(|ch| ch == ' ' || ch == '·');
                out.findings.push(Finding::new(
                    "cpu_arch",
                    "Architecture",
                    arch_trimmed,
                    spec_prov,
                    "",
                ));
            }
            if let Some(tdp) = c.tdp_w
                && tdp != 0.0 {
                    out.findings.push(Finding::new(
                        "cpu_tdp",
                        "TDP",
                        format!("{} W", format_g(tdp)),
                        spec_prov,
                        "",
                    ));
                }
        } else {
            let detail = res
                .candidates
                .iter()
                .map(|c| c.sku.as_str())
                .collect::<Vec<_>>()
                .join(", ");
            let unknown = res.unknown_keys.join(", ");
            let mut msg = String::new();
            if !detail.is_empty() {
                msg.push_str(&format!("possible: {detail}"));
            }
            if !unknown.is_empty() {
                msg.push_str(&format!(" not in catalog: {unknown}"));
            }
            out.findings
                .push(Finding::new("cpu_sku", "CPU", Value::Null, "unknown", msg));
        }

        if let Some(ref conflict) = res.conflict {
            out.flags.push(conflict.clone());
        }

        if let Some(m) = model {
            out.findings.push(Finding::new(
                "model",
                "Model",
                m.model.as_str(),
                "seller",
                "matched from title",
            ));
            let mprov = if m.verified() { "verified" } else { "inferred" };
            if let Some(slots) = m.memory_slots {
                let s_label = m.soldered_label();
                let detail = if !s_label.is_empty() {
                    s_label
                } else if m.verified() {
                    m.source_url.clone()
                } else {
                    "catalog entry not verified".to_string()
                };
                out.findings.push(Finding::new(
                    "ram_slots",
                    "SO-DIMM slots",
                    json!(slots),
                    mprov,
                    detail,
                ));
            }
            if let Some(max_gb) = m.max_memory_gb
                && max_gb > 0 {
                    let detail = if soldered_only {
                        "soldered: only as built, not upgradeable"
                    } else {
                        m.memory_type.as_str()
                    };
                    out.findings.push(Finding::new(
                        "ram_max",
                        "Max RAM",
                        format!("{max_gb} GB"),
                        mprov,
                        detail,
                    ));
                }
            if let Some((gb, where_stated)) = ram {
                out.findings.push(Finding::new(
                    "ram_installed",
                    "Installed RAM",
                    format!("{gb} GB"),
                    "seller",
                    where_stated,
                ));
            }
            if !m.storage.is_empty() {
                out.findings.push(Finding::new(
                    "storage",
                    "Storage interface",
                    m.storage.as_str(),
                    mprov,
                    "",
                ));
            }
            if !m.ethernet.is_empty() {
                out.findings.push(Finding::new(
                    "ethernet",
                    "Ethernet",
                    m.ethernet.as_str(),
                    mprov,
                    "",
                ));
            }
            if !m.charger.is_empty() {
                out.findings.push(Finding::new(
                    "charger_type",
                    "Power adapter",
                    m.charger.as_str(),
                    mprov,
                    "",
                ));
            }
        } else {
            out.findings.push(Finding::new(
                "model",
                "Model",
                Value::Null,
                "unknown",
                "no catalog model matched",
            ));
        }

        if is_board {
            out.findings.push(Finding::new(
                "kind",
                "Listing kind",
                "bare motherboard",
                "seller",
                "",
            ));
        }

        let func = evidence.functionality();
        let func_detail: Vec<&str> = evidence
            .working
            .iter()
            .take(2)
            .chain(evidence.untested.iter().take(2))
            .map(String::as_str)
            .collect();
        out.findings.push(Finding::new(
            "functionality",
            "Functionality",
            func.replace('_', " "),
            if func != "unknown" {
                "seller"
            } else {
                "unknown"
            },
            func_detail.join("; "),
        ));
        for (k, phrase) in &evidence.defects {
            out.findings.push(Finding::new(
                format!("defect_{k}"),
                damage::label(k),
                phrase.as_str(),
                "seller",
                "",
            ));
        }

        // --- hard requirements ---
        let reject_out = |mut ev: Evaluation, reason: String| -> Evaluation {
            ev.decision = Decision::Reject;
            ev.reject_reason = Some(reason);
            combine(ev, settings, delivered, false)
        };

        let mut review: Vec<String> = Vec::new();
        let exact = cpu.is_some() && res.sku_source != "inferred";
        let min_cores = req_u32(&req, "min_cores", 6);
        if let Some(c) = cpu
            && c.cores < min_cores {
                if exact && c.verified() {
                    return reject_out(
                        out,
                        format!("{}: {} cores (verified) < {min_cores}", c.sku, c.cores),
                    );
                }
                review.push(format!(
                    "{} likely has {} cores (not verified)",
                    c.sku, c.cores
                ));
            }
        if !exact {
            if req_str(&req, "unknown_cpu", "review") == "reject" {
                return reject_out(out, "CPU not identified by exact SKU".to_string());
            }
            let suffix = if cpu.is_some() {
                " (inferred from model)"
            } else {
                ""
            };
            review.push(format!("CPU not identified by exact SKU{suffix}"));
        } else if let Some(c) = cpu
            && !c.verified() {
                review.push(format!("{} specs not yet verified in catalog", c.sku));
            }
        if let Some(ref conflict) = res.conflict {
            review.push(conflict.clone());
        }

        let excluded_defects = req_str_vec(&req, "excluded_defects");
        let accepted_defects = req_str_vec(&req, "accepted_defects");
        if let Some(first_ex) = evidence
            .defects
            .keys()
            .find(|k| excluded_defects.iter().any(|e| e == *k))
        {
            return reject_out(
                out,
                format!("seller reports {}", damage::label(first_ex).to_lowercase()),
            );
        }
        for (k, phrase) in &evidence.defects {
            if !accepted_defects.iter().any(|a| a == k)
                && !excluded_defects.iter().any(|e| e == k)
            {
                out.risks.push(format!("{} ({phrase})", damage::label(k)));
            }
        }

        if func == "unknown" {
            match req_str(&req, "unknown_condition", "review") {
                "reject" => return reject_out(out, "functionality unverified".to_string()),
                "review" => review.push("functionality not stated (untested / as-is)".to_string()),
                _ => {}
            }
        }

        let min_ram_slots = req_u32(&req, "min_ram_slots", 0);
        let hint = if model.and_then(|m| m.memory_slots).is_some() {
            None
        } else {
            let extra = format!(
                "{} {}",
                listing.condition_description.as_deref().unwrap_or(""),
                aspect(listing, &MEMORY_TYPE_ASPECTS)
            );
            soldered_hint(&listing.title, &extra)
        };
        if let Some(ref h) = hint {
            out.findings.push(Finding::new(
                "ram_slots",
                "SO-DIMM slots",
                json!(0),
                "inferred",
                format!("memory looks soldered: {h}"),
            ));
            if min_ram_slots > 0 {
                return reject_out(
                    out,
                    format!("memory looks soldered ({h}); {min_ram_slots} SO-DIMM slots required"),
                );
            }
        }

        let min_max_ram_gb = req_u32(&req, "min_max_ram_gb", 32);
        if let Some(m) = model {
            if let Some(slots) = m.memory_slots
                && slots < min_ram_slots {
                    if m.verified() {
                        return reject_out(
                            out,
                            format!("{} has {} SO-DIMM slots", m.model, slots),
                        );
                    }
                    review.push("slot count below requirement (unverified)".to_string());
                }
            if soldered_only && ceiling.is_none() && min_max_ram_gb > 0 {
                review.push("RAM is soldered and the installed amount is not stated".to_string());
            } else if let Some(ceil) = ceiling
                && ceil > 0 && ceil < min_max_ram_gb {
                    let why = if soldered_only {
                        format!("{} has {ceil} GB soldered RAM (not upgradeable)", m.model)
                    } else {
                        format!("{} supports {ceil} GB max", m.model)
                    };
                    if m.verified() {
                        return reject_out(out, why);
                    }
                    review.push(format!("RAM ceiling below requirement (unverified): {why}"));
                }
        } else if min_max_ram_gb > 0 {
            review.push("RAM ceiling unknown (model not identified)".to_string());
        }

        if req_str(&req, "ssd", "preferred") == "required"
            && evidence.defects.contains_key("missing_ssd")
        {
            return reject_out(out, "no SSD and SSD required".to_string());
        }
        if req_str(&req, "charger", "preferred") == "required"
            && evidence.defects.contains_key("missing_charger")
        {
            return reject_out(out, "no charger and charger required".to_string());
        }
        if req_str(&req, "cooling", "strongly_preferred") == "required"
            && evidence.defects.contains_key("missing_cooling")
        {
            return reject_out(out, "cooling assembly missing".to_string());
        }
        if evidence.defects.contains_key("missing_cooling") {
            out.risks
                .push("cooling assembly missing: board cannot run without the right heatsink/fan".to_string());
        }
        if !listing.shipping_known {
            out.flags
                .push("shipping not reported; delivered price may be higher".to_string());
        }
        if listing.buying_options.iter().any(|o| o == "BEST_OFFER")
            && let (Some(max_p), Some(deliv)) = (search.max_delivered_price, delivered) {
                let max_f = max_p.to_f64().unwrap_or(f64::INFINITY);
                if deliv > max_f {
                    review.push(format!(
                        "over the cap; needs an accepted Best Offer of ≤ ${max_f:.2} delivered"
                    ));
                }
            }
        if !review.is_empty() {
            out.decision = Decision::Review;
            review.append(&mut out.flags);
            out.flags = review;
        }

        // --- valuation ---
        for k in [
            "missing_charger",
            "missing_ssd",
            "missing_cooling",
            "missing_ram",
            "battery_issue",
            "broken_screen",
        ] {
            if evidence.defects.contains_key(k)
                && let Some(&cost) = val.extra_costs.get(k)
                    && cost != 0.0 {
                        out.extra_costs.insert(damage::label(k).to_string(), cost);
                    }
        }
        if req_str(&req, "charger", "preferred") != "any"
            && !evidence.defects.contains_key("missing_charger")
            && !charger_mention_re().is_match(&text)
        {
            out.flags.push("charger not mentioned".to_string());
        }

        let mut p = val.success_probability.get(func).copied().unwrap_or(0.65);
        let penalty: f64 = evidence
            .defects
            .keys()
            .map(|k| val.defect_penalty.get(k).copied().unwrap_or(0.0))
            .sum();
        p = (p - penalty).clamp(0.05, 0.95);

        let cores = if let Some(c) = cpu {
            c.cores
        } else if !res.candidates.is_empty() {
            res.candidates.iter().map(|c| c.cores).min().unwrap_or(4)
        } else {
            4
        };
        let threads = cpu.map(|c| c.threads).unwrap_or(cores);
        let mult = if let Some(c) = cpu {
            val.arch_multiplier
                .get(&c.architecture)
                .copied()
                .unwrap_or(1.0)
        } else {
            0.9
        };
        let ev_worth = val.base_value
            + cores as f64 * val.per_core * mult
            + if threads > cores { val.smt_bonus } else { 0.0 };
        let extra: f64 = out.extra_costs.values().sum();
        let worth = (p * ev_worth - extra).max(0.0);
        out.expected_value = Some(round_dp(worth, 2));
        let margin = val.min_margin_pct / 100.0;
        let cap = search
            .max_delivered_price
            .and_then(|d| d.to_f64())
            .unwrap_or(f64::INFINITY);
        out.max_offer = Some(round_dp((worth * (1.0 - margin)).min(cap).max(0.0), 2));
        out.findings.push(Finding::new(
            "success_p",
            "Est. probability board works",
            format!("{}%", round_i64(p * 100.0)),
            "inferred",
            "heuristic from seller claims; not calibrated until outcomes are recorded",
        ));

        // --- sub-scores ---
        let v_score = delivered
            .map(|d| value_score(d, worth))
            .unwrap_or(40.0);
        out.scores.insert("value".to_string(), v_score);

        let pref_cores = req_u32(&req, "preferred_cores", 0);
        let pref = if pref_cores > 0 { pref_cores } else { min_cores };
        let comp = 25.0
            + (cores.min(16) as f64 / pref.max(1) as f64) * 60.0
            + if threads > cores { 5.0 } else { 0.0 }
            + (mult - 1.0) * 30.0;
        out.scores.insert(
            "compute".to_string(),
            clamp(if cpu.is_some() { comp } else { comp - 15.0 }, 0.0, 100.0),
        );

        let low_fb = listing
            .seller_feedback_pct
            .is_some_and(|fb| fb < Decimal::from(98));
        out.scores.insert(
            "repair_risk".to_string(),
            clamp(
                p * 100.0 - 5.0 * out.risks.len() as f64 - if low_fb { 10.0 } else { 0.0 },
                0.0,
                100.0,
            ),
        );

        let mut cl = 10.0;
        if let Some(m) = model {
            cl += match m.memory_slots {
                None => 15.0,
                Some(0) => 0.0,
                Some(1) => 15.0,
                Some(_) => 35.0,
            };
            let mx = ceiling.unwrap_or(0);
            let pref_ram = {
                let pr = req_u32(&req, "preferred_max_ram_gb", 0);
                if pr > 0 { pr } else { 64 }
            };
            cl += if mx >= pref_ram {
                30.0
            } else if mx >= min_max_ram_gb {
                20.0
            } else {
                5.0
            };
            if m.storage.to_lowercase().contains("nvme") {
                cl += 10.0;
            }
            if m.ethernet.to_lowercase().starts_with("yes") {
                cl += 5.0;
            }
            let priority_models = req_str_vec(&req, "priority_models");
            if priority_models.iter().any(|pm| pm == &m.model) {
                cl += 10.0;
            }
        } else {
            cl += 25.0;
        }
        if let Some(c) = cpu
            && c.tdp_w.is_some_and(|t| t > 0.0 && t <= 28.0) {
                cl += 10.0;
            }
        out.scores.insert("cluster".to_string(), clamp(cl, 0.0, 100.0));

        let mut conf = 0.0;
        conf += if exact {
            30.0
        } else if cpu.is_some() {
            10.0
        } else {
            0.0
        };
        if cpu.is_some_and(CpuSpec::verified) {
            conf += 20.0;
        }
        if model.is_some() {
            conf += 15.0;
        }
        if model.is_some_and(ModelSpec::verified) {
            conf += 5.0;
        }
        if listing.details_fetched {
            conf += 15.0;
        }
        if listing.shipping_known {
            conf += 10.0;
        }
        conf += if res.conflict.is_none() { 5.0 } else { -15.0 };
        out.scores
            .insert("confidence".to_string(), clamp(conf, 0.0, 100.0));

        let name: String = if let Some(m) = model {
            m.model.clone()
        } else {
            listing.title.chars().take(60).collect()
        };
        out.headline = if let Some(c) = cpu {
            format!("{name} — {} ({}C/{}T)", c.sku, c.cores, c.threads)
        } else {
            name
        };

        combine(out, settings, delivered, listing.is_auction())
    }
}

/// Default "High-Core Laptop Rescue — Under $100" saved search spec.
pub fn default_rescue_search() -> SearchSpec {
    let hw = HardwareEvaluator::new();
    let mut req = hw.default_requirements();
    req.insert("priority_models".into(), json!(PRIORITY_MODELS));
    SearchSpec {
        id: 1,
        name: "High-Core Laptop Rescue — Under $100".to_string(),
        keywords: "ryzen".to_string(),
        source: "ebay".to_string(),
        exclude_keywords: vec![
            "chromebook".to_string(),
            "lot of".to_string(),
            "empty box".to_string(),
        ],
        category_ids: vec!["177".to_string()],
        listing_types: vec![
            "FIXED_PRICE".to_string(),
            "BEST_OFFER".to_string(),
            "AUCTION".to_string(),
        ],
        condition_ids: Vec::new(),
        max_delivered_price: Some(Decimal::new(9999, 2)),
        item_location_country: Some("US".to_string()),
        evaluator: "hardware".to_string(),
        requirements: req,
        poll_interval_s: 180,
        priority: 1,
        ..SearchSpec::default()
    }
}
