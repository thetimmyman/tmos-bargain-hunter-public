//! Deterministic defect and functionality evidence from listing text.

use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use indexmap::IndexMap;
use regex::Regex;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Severity {
    Critical,
    Risk,
    Acceptable,
}

pub struct DefectRule {
    pub key: &'static str,
    pub label: &'static str,
    pub severity: Severity,
    pub negatable: bool,
    pub patterns: Vec<Regex>,
}

fn compile_std(pats: &[&str]) -> Vec<Regex> {
    pats.iter()
        .map(|p| Regex::new(&format!("(?i){p}")).expect("valid defect regex"))
        .collect()
}

fn compile_fancy(pats: &[&str]) -> Vec<FancyRegex> {
    pats.iter()
        .map(|p| FancyRegex::new(&format!("(?i){p}")).expect("valid fancy regex"))
        .collect()
}

pub fn defect_rules() -> &'static [DefectRule] {
    static RULES: OnceLock<Vec<DefectRule>> = OnceLock::new();
    RULES.get_or_init(|| {
        vec![
            DefectRule {
                key: "liquid_damage",
                label: "Liquid damage",
                severity: Severity::Critical,
                negatable: true,
                patterns: compile_std(&[
                    r"liquid[\s-]*(damage|damaged|spill|spilled|exposure|contact)",
                    r"water[\s-]*(damage|damaged|spill|spilled)",
                    r"(coffee|soda|drink|tea|beer|wine)[\s-]*(spill|spilled|damage)",
                    r"\bspilled\b",
                    r"corrosion",
                    r"corroded",
                ]),
            },
            DefectRule {
                key: "no_post",
                label: "No POST / no display output",
                severity: Severity::Critical,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno[\s-]*post\b",
                    r"(does ?n[o']?t|wo ?n'?t|will not|doesnt|wont|fails to|not)\s*(post|boot)\b",
                    r"no\s*(boot|display|video|image)\b",
                    r"black screen",
                    r"blank screen",
                    r"boot ?loop",
                ]),
            },
            DefectRule {
                key: "no_power",
                label: "No power",
                severity: Severity::Critical,
                negatable: false,
                patterns: compile_std(&[
                    r"(does ?n[o']?t|wo ?n'?t|will not|doesnt|wont|not|never)\s*(power|turn|switch)\s*on",
                    r"\bno[\s-]*power\b",
                    r"\b(completely|totally|unit is|laptop is|it'?s|board is)\s*dead\b",
                    r"no\s*(lights|led)\b",
                    r"not\s*powering",
                ]),
            },
            DefectRule {
                key: "motherboard_failure",
                label: "Motherboard failure",
                severity: Severity::Critical,
                negatable: true,
                patterns: compile_std(&[
                    r"(bad|faulty|dead|failed|broken|shorted|damaged)\s*(mother ?board|main ?board|system ?board|logic ?board|board)\b",
                    r"(mother ?board|main ?board|system ?board)\s*(issue|problem|fault|failure|is bad|not working)",
                    r"\bshort(ed)?\s*circuit\b",
                ]),
            },
            DefectRule {
                key: "cpu_power_damage",
                label: "CPU or power-circuit damage",
                severity: Severity::Critical,
                negatable: false,
                patterns: compile_std(&[
                    r"(burn(t|ed)?|burnt|scorched|melted)\s*(mark|component|chip|board|port)?",
                    r"(charging|dc[\s-]*in|usb[\s-]*c)\s*(port|circuit|ic)\s*(damaged|broken|bad|not working|issue)",
                    r"\bwon'?t\s*charge\b",
                    r"(does ?n[o']?t|will not|not)\s*charg(e|ing)\b",
                ]),
            },
            DefectRule {
                key: "bios_locked",
                label: "BIOS / admin password",
                severity: Severity::Critical,
                negatable: true,
                patterns: compile_std(&[
                    r"bios\s*(is\s*)?(locked|lock|password|pw|pass)\b",
                    r"(admin|supervisor|setup|power[\s-]*on)\s*(password|pw)\b",
                    r"password\s*(locked|protected)",
                    r"locked\s*bios",
                ]),
            },
            DefectRule {
                key: "management_locked",
                label: "Device-management / activation lock",
                severity: Severity::Critical,
                negatable: true,
                patterns: compile_std(&[
                    r"computrace",
                    r"absolute\s*(persistence|lock|software)",
                    r"\bmdm\b",
                    r"\bintune\b",
                    r"autopilot",
                    r"(remote|enterprise|corporate)\s*(managed|management|lock(ed)?)",
                    r"managed by (your|an|the) organi[sz]ation",
                    r"activation\s*lock",
                    r"\blo[ck]+ed\s*(by|to)\s*(company|organization|school)",
                ]),
            },
            DefectRule {
                key: "intermittent",
                label: "Intermittent shutdowns / instability",
                severity: Severity::Critical,
                negatable: true,
                patterns: compile_std(&[
                    r"(randomly|random|intermittent(ly)?|keeps)\s*(shut(s|ting)?\s*(off|down)|restart(s|ing)?|reboot(s|ing)?|crash(es|ing)?)",
                    r"shuts?\s*(off|down)\s*(randomly|after|when)",
                    r"overheat(s|ing)?\s*(and|then)?\s*(shut|turn)",
                    r"reboots?\s*(on\s+(its|their)\s+own|by\s+itself|itself)",
                    r"(reboots?|restarts?)\s+(constantly|repeatedly|endlessly|in\s+a\s+loop)",
                ]),
            },
            DefectRule {
                key: "missing_board",
                label: "Motherboard / CPU missing",
                severity: Severity::Critical,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno\s*(mother ?board|main ?board|system ?board|logic ?board|cpu|processor)\b",
                    r"(mother ?board|cpu|processor)\s*(removed|missing|not included)",
                    r"(shell|chassis|housing)\s*only",
                ]),
            },
            DefectRule {
                key: "missing_cooling",
                label: "Cooling assembly missing",
                severity: Severity::Risk,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno\s*(fan|heat ?sink|cooler|cooling)\b",
                    r"(fan|heat ?sink|cooler|cooling)\s*(assembly\s*)?(removed|missing|not included)",
                    r"(fan|heat ?sink)\s*(broken|bad|noisy|not working|grinding)",
                ]),
            },
            DefectRule {
                key: "broken_screen",
                label: "Broken / missing LCD",
                severity: Severity::Acceptable,
                negatable: false,
                patterns: compile_std(&[
                    r"(cracked|broken|damaged|smashed|shattered|bad|dead)\s*(lcd|screen|display|panel)",
                    r"\bno\s*(lcd|screen|display panel)\b",
                    r"(lcd|screen|display)\s*(cracked|broken|damaged|missing|removed|not included|lines|bleed)",
                ]),
            },
            DefectRule {
                key: "damaged_hinge",
                label: "Damaged hinges",
                severity: Severity::Acceptable,
                negatable: true,
                patterns: compile_std(&[
                    r"(broken|damaged|loose|cracked|bad)\s*hinges?",
                    r"hinges?\s*(broken|damaged|loose|cracked|bad)",
                ]),
            },
            DefectRule {
                key: "chassis_damage",
                label: "Bent / cracked / scratched chassis",
                severity: Severity::Acceptable,
                negatable: true,
                patterns: compile_std(&[
                    r"(bent|dented|cracked|broken|damaged)\s*(chassis|case|housing|bezel|lid|palm ?rest|bottom|corner)",
                    r"(chassis|case|housing|bezel|lid|palm ?rest)\s*(bent|dented|cracked|broken|damaged)",
                ]),
            },
            DefectRule {
                key: "keyboard_broken",
                label: "Broken keyboard / trackpad",
                severity: Severity::Acceptable,
                negatable: true,
                patterns: compile_std(&[
                    r"(missing|broken)\s*keys?\b",
                    r"keyboard\s*(broken|damaged|not working|missing|issue)",
                    r"(trackpad|touchpad|track pad|touch pad)\s*(broken|damaged|not working|missing|issue)",
                    r"(broken|bad|damaged)\s*(keyboard|trackpad|touchpad)",
                ]),
            },
            DefectRule {
                key: "battery_issue",
                label: "Failed / missing battery",
                severity: Severity::Acceptable,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno\s*battery\b",
                    r"battery\s*(missing|removed|not included|dead|bad|swollen|needs replac\w*|does not hold|won'?t hold)",
                    r"(dead|bad|swollen)\s*battery",
                    r"battery\s*(will not|won'?t|does ?n'?t|doesnt|not)\s*(hold|charge)",
                ]),
            },
            DefectRule {
                key: "missing_ram",
                label: "RAM missing",
                severity: Severity::Acceptable,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno\s*(ram|memory)\b",
                    r"(ram|memory)\s*(removed|missing|not included)",
                    r"without\s*(ram|memory)",
                ]),
            },
            DefectRule {
                key: "missing_ssd",
                label: "SSD / storage missing",
                severity: Severity::Acceptable,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno\s*(ssd|hdd|hard ?drive|storage|drive|nvme|os)\b",
                    r"(ssd|hdd|hard ?drive|storage|drive)\s*(removed|missing|not included)",
                    r"without\s*(ssd|hard ?drive|storage|drive)",
                    r"\bmissing\b[^.;]{0,25}\b(ssd|hdd|hard ?drive|storage)\b",
                ]),
            },
            DefectRule {
                key: "missing_charger",
                label: "Charger missing",
                severity: Severity::Acceptable,
                negatable: false,
                patterns: compile_std(&[
                    r"\bno\s*(charger|power ?adapter|ac ?adapter|power ?cord|power ?supply)\b",
                    r"(charger|power ?adapter|ac ?adapter)\s*(not included|missing)",
                    r"without\s*(a\s*)?(charger|adapter)",
                    r"\bmissing\b[^.;]{0,25}\b(charger|power ?adapter|ac ?adapter)\b",
                ]),
            },
            DefectRule {
                key: "cosmetic",
                label: "Cosmetic damage",
                severity: Severity::Acceptable,
                negatable: true,
                patterns: compile_std(&[
                    r"scratch(es|ed)?",
                    r"\bscuff(s|ed)?\b",
                    r"cosmetic\s*(damage|wear|issues?)",
                    r"\bdents?\b",
                ]),
            },
        ]
    })
}

pub fn default_accepted() -> Vec<String> {
    defect_rules()
        .iter()
        .filter(|r| r.severity == Severity::Acceptable)
        .map(|r| r.key.to_string())
        .collect()
}

pub fn default_excluded() -> Vec<String> {
    defect_rules()
        .iter()
        .filter(|r| r.severity == Severity::Critical)
        .map(|r| r.key.to_string())
        .collect()
}

fn part_only_patterns() -> &'static [FancyRegex] {
    static PATS: OnceLock<Vec<FancyRegex>> = OnceLock::new();
    PATS.get_or_init(|| {
        compile_fancy(&[
            r"\b(lcd|screen|display)\s*(assembly|panel|only|replacement)\b",
            r"\b(keyboard|palm ?rest|bottom ?(case|cover)|top ?cover|bezel|hinges?)\s*(only|replacement|assembly)?\s*(for|fits)\b",
            r"\b(heat ?sinks?|fans?|coolers?|batter(y|ies)|chargers?|adapters?|ssds?|ram|memory)\s*(and\s+(heat ?sink|fan|cooler)s?)?\s*(for|fits|compatible)\b(?!\s*(parts|repair))",
            r"\breplacement\s*part\b",
            r"\bbox\s*only\b",
            r"\buser\s*manual\b",
        ])
    })
}

fn working_patterns() -> &'static [FancyRegex] {
    static PATS: OnceLock<Vec<FancyRegex>> = OnceLock::new();
    PATS.get_or_init(|| {
        compile_fancy(&[
            r"(powers?|turns?)\s*on\b(?!\s*(but\s*)?(no|with no))",
            r"boots?\s*(to|into|up)\s*(bios|windows|linux|os|desktop|uefi)",
            r"(posts|passes post|post screen)",
            r"tested\s*(and\s*)?(working|works|good|ok|fine)",
            r"fully\s*(functional|working)",
            r"works\s*(great|perfectly|fine|well)",
            r"(bios|uefi)\s*(screen|accessible|unlocked|opens)",
            r"\bboots?\b(?!\s*loop)",
        ])
    })
}

fn untested_patterns() -> &'static [Regex] {
    static PATS: OnceLock<Vec<Regex>> = OnceLock::new();
    PATS.get_or_init(|| {
        compile_std(&[
            r"\buntested\b",
            r"\bnot\s*tested\b",
            r"\bunable\s*to\s*test\b",
            r"\bcan'?t\s*test\b",
            r"\bsold\s*as[\s-]*is\b",
            r"\bas[\s-]*is\b",
            r"\bfor\s*parts\b",
            r"\bparts\s*only\b",
            r"\bunknown\s*(condition|working|status)\b",
            r"\bno\s*charger\s*to\s*test\b",
        ])
    })
}

fn negation_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b(no|not|never|without|free of|zero|none|n't)\b[^.;!?\n]{0,18}$").unwrap()
    })
}

fn newline_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\s*\n\s*").unwrap())
}

#[derive(Debug, Clone)]
pub struct Evidence {
    pub defects: IndexMap<String, String>,
    pub working: Vec<String>,
    pub untested: Vec<String>,
    pub part_only: Option<String>,
}

impl Evidence {
    /// `claimed_working` | `claimed_broken` | `unknown`
    pub fn functionality(&self) -> &'static str {
        let has_critical = self.defects.keys().any(|k| {
            defect_rules()
                .iter()
                .find(|r| r.key == k)
                .is_some_and(|r| r.severity == Severity::Critical)
        });
        if has_critical {
            return "claimed_broken";
        }
        if !self.working.is_empty() {
            return "claimed_working";
        }
        "unknown"
    }
}

fn prefix_window(text: &str, byte_pos: usize, max_chars: usize) -> &str {
    let prefix = &text[..byte_pos];
    let mut start_byte = byte_pos;
    for (count, (idx, _)) in prefix.char_indices().rev().enumerate() {
        start_byte = idx;
        if count + 1 >= max_chars {
            break;
        }
    }
    &text[start_byte..byte_pos]
}

fn find_first_std(patterns: &[Regex], text: &str, negatable: bool) -> Option<String> {
    for p in patterns {
        for m in p.find_iter(text) {
            if negatable && negation_re().is_match(prefix_window(text, m.start(), 24)) {
                continue;
            }
            return Some(m.as_str().to_string());
        }
    }
    None
}

fn find_first_fancy(patterns: &[FancyRegex], text: &str, negatable: bool) -> Option<String> {
    for p in patterns {
        for m in p.find_iter(text).flatten() {
            if negatable && negation_re().is_match(prefix_window(text, m.start(), 24)) {
                continue;
            }
            return Some(m.as_str().to_string());
        }
    }
    None
}

pub fn scan(text: &str, title: &str) -> Evidence {
    let replaced = newline_re().replace_all(text, " . ");
    let t = replaced.split_whitespace().collect::<Vec<_>>().join(" ");

    let mut defects = IndexMap::new();
    for rule in defect_rules() {
        if let Some(hit) = find_first_std(&rule.patterns, &t, rule.negatable) {
            defects.insert(rule.key.to_string(), hit);
        }
    }

    let working: Vec<String> = working_patterns()
        .iter()
        .filter_map(|p| find_first_fancy(std::slice::from_ref(p), &t, true))
        .collect();

    let untested: Vec<String> = untested_patterns()
        .iter()
        .filter_map(|p| find_first_std(std::slice::from_ref(p), &t, true))
        .collect();

    let part_only = if !title.is_empty() {
        find_first_fancy(part_only_patterns(), title, false)
    } else {
        None
    };

    Evidence {
        defects,
        working,
        untested,
        part_only,
    }
}

pub fn label(key: &str) -> &str {
    defect_rules()
        .iter()
        .find(|r| r.key == key)
        .map(|r| r.label)
        .unwrap_or(key)
}
